"""Read-only continuous navigation composed from catalog and collection ports."""

from collections import OrderedDict
import hashlib
import io
import time
from contextlib import contextmanager, nullcontext
from threading import BoundedSemaphore, Lock

from PIL import Image, ImageOps

from pvi_core.assets.query_types import BrowseFilters, uses_people_order
from pvi_core.assets.display_source import display_source as raster_source
from pvi_core.assets.raster import (
    BROWSER_ORIGINAL_FORMATS,
    MIME,
    animated_webp,
    preview_guard,
    psd_display_composite,
)
from pvi_core.collections.mixed_rule import base_only
from pvi_core.kernel.browse_timing import measure
from pvi_core.kernel.navigation import NavigationTokens, film_neighbors
from pvi_core.kernel.tag_types import canonical, checksum, require
from pvi_core.kernel.types import PVIError
from pvi_core.workflows.detail_scheduler import DetailScheduler

MEDIA_BUDGET = 128 * 1024**2
ORIGINAL_SUPPORTED_BYTES = 32 * 1024**2
WEBP_PLAYBACK_FRAMES = 256
WEBP_PLAYBACK_PIXELS = 128_000_000


class BrowseNavigation:
    def __init__(self, store, assets, manual, albums, max_pixels=40_000_000):
        self.max_pixels = max_pixels
        self.store, self.assets, self.manual, self.albums = store, assets, manual, albums
        self.tokens = NavigationTokens()
        self.slots = BoundedSemaphore(2)
        self.details = DetailScheduler(self.slots)
        self.psd_lock = Lock()
        self.psd_cached = OrderedDict()

    def stamp(self, tx, origin, *, detail=False):
        value = {k: self.store.revision(tx, k) for k in ("catalog", "asset_user", "capability")}
        if detail:
            value["catalog"] -= self.store.revision(tx, "catalog_append")
            value["detail"] = True
        value.update(store_id=self.store.local_user(tx), boot_epoch=self.store.epoch(tx))
        if uses_people_order(origin.get("filters", {})):
            from pvi_core.people.catalog import gallery_revision
            value["people"] = gallery_revision(tx)
        if origin["kind"] == "MANUAL_ALBUM":
            value["album"] = self.manual.navigation_revision(tx, origin["album_id"])
        elif origin["kind"] == "QUERY" and (
            origin.get("uses_tags")
            or origin.get("order_by_tags")
            or origin.get("tag_status")
            or origin.get("label_presence")
            or (origin.get("filter_query") or "").strip()
        ):
            self.albums.tags.available()
            value.update(self.albums.stamp(tx))
            for field in ("projection", "source_set"):
                expected = origin.get(f"expected_{field}_id")
                require(
                    expected is None or value[field] == expected,
                    "NAVIGATION_STALE",
                    "已发布标签已更新，请返回图库重新搜图",
                )
            alias_revision = origin.get("expected_tag_aliases_revision")
            value["tag_aliases"] = self.store.revision(tx, "tag_aliases")
            if alias_revision is not None:
                require(
                    value["tag_aliases"] == alias_revision,
                    "NAVIGATION_STALE",
                    "标签别名已更新，请返回图库重新搜图",
                )
        elif origin["kind"] == "SMART_ALBUM":
            self.albums.collections.available()
            album = self.albums.collections.get(tx, origin["album_id"])
            if not base_only(album["definition"]):
                self.albums.tags.available()
            require(album["state"] == "ACTIVE", "NAVIGATION_STALE", "相册已归档")
            value.update(self.albums.stamp(tx, album["definition"]))
            value.update(album=album["revision"], query_schema=album["definition"]["query_schema_version"])
        return value

    def detail_stamp(self, tx, original):
        # A detail ticket is authorized by the specific file and its verified bytes.
        return {"detail": True, "asset_bound": True, "allow_original": original,
                "store_id": self.store.local_user(tx), "boot_epoch": self.store.epoch(tx)}

    def assert_stamp(self, tx, origin, expected):
        current = (self.detail_stamp(tx, expected["allow_original"]) if expected.get("asset_bound")
                   else self.stamp(tx, origin, detail=expected.get("detail") is True))
        if "people" in expected and "people" not in current:
            # Signed media tickets omit the original catalog filters.
            from pvi_core.people.catalog import gallery_revision
            current["people"] = gallery_revision(tx)
        require(current["store_id"] == expected["store_id"], "NAVIGATION_CONTEXT_INVALID", status=403)
        require(current == expected, "NAVIGATION_STALE", "结果集已变化，请刷新")

    def window(self, tx, body, *, filmstrip=False):
        origin = body["origin"]
        navigation = {k: body[k] for k in ("action", "current_asset_id")} | {"filmstrip": filmstrip}
        filters = BrowseFilters().model_dump() | {"cursor": None, "limit": 3}
        if origin["kind"] == "CATALOG":
            filters.update(BrowseFilters.model_validate(origin["filters"]).model_dump())
            if filmstrip and body["action"] == "OPEN":
                navigation["ids_only"] = True
            return self.assets.browse_navigation(tx, filters, navigation)
        if origin["kind"] == "QUERY":
            result = self.albums.catalog_query.execute(
                tx, origin, navigation=navigation, explanations=not filmstrip,
            )
            self.albums.catalog_query.verify_result(tx, result)
            return result
        if origin["kind"] == "MANUAL_ALBUM":
            result = self.manual.members(tx, origin["album_id"], "VISIBLE", None, 3, navigation)
        else:
            album = self.albums.collections.get(tx, origin["album_id"])
            self.albums.validate_saved(tx, album)
            result = self.albums.execute(tx, album["definition"], navigation=navigation)
            self.albums.verify_result(tx, result)
            result["total_count"] = result["count"]
            # Even an include_hidden smart album cannot grant hidden-media access.
            require(not any(a.get("hidden") for a in result["items"]), "NAVIGATION_CURRENT_UNAVAILABLE")
            if album["definition"]["version"] == 3:
                return result
            filters["library_ids"] = self.albums.scope(tx, album["definition"])[0]
        selected = []
        for item in result["items"]:
            one = self.assets.browse_navigation(
                tx, filters, {"action": "OPEN", "current_asset_id": item["asset_id"]}
            )
            selected.append(one["items"][one["position"] - one["window_start"]])
        return result | {"items": selected}

    @staticmethod
    def describe(raw, *, allow_animation=False):
        try:
            with Image.open(io.BytesIO(raw)) as image:
                require(image.format in MIME, "MEDIA_DESCRIPTION_INVALID")
                if allow_animation and image.format == "WEBP":
                    frames = image.n_frames
                    require(frames == 1 or (frames <= WEBP_PLAYBACK_FRAMES
                            and image.width * image.height * frames <= WEBP_PLAYBACK_PIXELS),
                            "MEDIA_RESOURCE_LIMIT", "动画 WebP 超过播放预算，可查看静态预览。", 422)
                elif not (allow_animation and image.format == "GIF"):
                    require(getattr(image, "n_frames", 1) == 1, "MEDIA_DESCRIPTION_INVALID")
                require(image.width * image.height * 4 <= MEDIA_BUDGET, "MEDIA_RESOURCE_LIMIT")
                result = {"width": image.width, "height": image.height, "format": image.format}
                image.verify()
                return result
        except (OSError, ValueError, Image.DecompressionBombError) as exc:
            raise PVIError("MEDIA_DESCRIPTION_INVALID", "媒体描述无效", 409) from exc

    def preview_content(self, asset_id):
        try:
            return self.assets.thumbnail(asset_id)
        except OSError as exc:
            raise PVIError("THUMBNAIL_NOT_READY", "预览缓存已不可读，请重新读取", 404) from exc

    def preview(self, asset_id):
        try:
            raw = self.preview_content(asset_id)
        except PVIError as exc:
            if exc.code == "THUMBNAIL_NOT_READY":
                return {
                    "available": False,
                    "width": None,
                    "height": None,
                    "format": None,
                    "limited": None,
                }, None
            raise
        description = self.describe(raw)
        return {"available": True, **description, "limited": True, "byte_size": len(raw)}, hashlib.sha256(
            raw
        ).hexdigest()

    def navigate(self, body, *, detail=False, original=False, asset_only=False):
        origin = body["origin"]
        context = self.tokens.open(body["context"], "navigation") if body["context"] else None
        if context:
            require(
                context["query_hash"] == checksum(origin)
                and context["current_anchor"] == body["current_asset_id"],
                "NAVIGATION_CONTEXT_INVALID",
                status=403,
            )
        with self.store.read() as tx:
            stamp = self.detail_stamp(tx, original) if detail else self.stamp(tx, origin)
            if context:
                require(
                    context["stamp"]["store_id"] == stamp["store_id"],
                    "NAVIGATION_CONTEXT_INVALID",
                    status=403,
                )
                require(context["stamp"] == stamp, "NAVIGATION_STALE")
            if origin["kind"] not in {"CATALOG", "QUERY"}:
                require(origin["expected_album_revision"] == stamp["album"], "NAVIGATION_STALE")
            if asset_only:
                filters = BrowseFilters.model_validate(origin["filters"]).model_dump()
                rows = self.assets.browse_candidates(
                    tx, filters | {"cursor": None, "limit": 1}, [body["current_asset_id"]],
                )["items"]
                require(rows, "NAVIGATION_CURRENT_UNAVAILABLE", "当前原图不可用。", 404)
                result = {"items": rows, "position": 0, "window_start": 0, "total_count": 1}
            else:
                result = self.window(tx, body)
        expires = context["expires_at"] if context else time.time() + 1800
        position, start = result["position"], result["window_start"]
        rows = []
        for index, item in enumerate(result["items"], start):
            rows.append(self.present(item, origin, stamp, expires, index == position and (not detail or original)))
        with self.store.read() as tx:
            self.assert_stamp(tx, origin, stamp)
        current = rows[position - start]
        context = self.tokens.seal(
            "navigation",
            {
                "stamp": stamp,
                "query_hash": checksum(origin),
                "current_anchor": current["asset_id"],
                "expires_at": expires,
                "version": 1,
            },
        )
        return {
            "version": 1,
            "context": context,
            "origin_kind": origin["kind"],
            "read_revision": checksum(stamp),
            "current": current,
            "previous": rows[position - start - 1] if position else None,
            "next": rows[position - start + 1] if position + 1 < result["total_count"] else None,
            "at_first": position == 0,
            "at_last": position + 1 == result["total_count"],
            "total_count": result["total_count"],
        }

    def adjacent(self, body, *, include_span=False):
        origin = body["origin"]
        with self.store.read() as tx:
            stamp = self.stamp(tx, origin, detail=True)
            result = self.window(tx, body, filmstrip=True)
        with self.store.read() as tx:
            self.assert_stamp(tx, origin, stamp)
        ids = [item["asset_id"] for item in result["items"]]
        return film_neighbors(ids, result["position"], result["total_count"], result["window_start"]) | {
            "projection": stamp.get("projection"), "sourceSet": stamp.get("source_set"),
            **({"span": result["span"]} if include_span and "span" in result else {}),
        }

    def desktop_ticket(self, asset_id, variant):
        """Same catalog qualification as asset-only detail, scoped to one display variant."""
        require(variant in {"detail", "psd-composite"}, "NAVIGATION_CONTEXT_INVALID", status=403)
        origin = {"kind": "CATALOG", "filters": {}}
        filters = BrowseFilters().model_dump() | {"cursor": None, "limit": 1}
        with self.store.read() as tx:
            stamp = self.detail_stamp(tx, False)
            rows = self.assets.browse_candidates(tx, filters, [asset_id])["items"]
            require(rows, "NAVIGATION_CURRENT_UNAVAILABLE", "当前原图不可用。", 404)
        item = self.present(rows[0], origin, stamp, time.time() + 1800, display=variant)
        with self.store.read() as tx:
            self.assert_stamp(tx, origin, stamp)
        return item

    def present(self, item, origin, stamp, expires, original_allowed=False, *, display=None):
        public = {
            k: item[k]
            for k in (
                "asset_id",
                "file_id",
                "file_revision",
                "library_id",
                "library_revision",
                "width",
                "height",
                "format",
                "display_name",
            )
        }
        public["qualification_key"] = checksum(
            {
                "stamp": stamp,
                "api_epoch": self.tokens.api_epoch,
                "origin": checksum(origin),
                "asset": item["asset_id"],
                "sha": item["sha256"],
                "file": item["file_id"],
                "file_revision": item["file_revision"],
                "library_revision": item["library_revision"],
            }
        )
        public["original_byte_size"] = item["size"]
        public["original_supported"] = (
            item["format"] in BROWSER_ORIGINAL_FORMATS
            and item["width"] * item["height"] * 4 <= ORIGINAL_SUPPORTED_BYTES
            and item["size"] <= 32 * 1024**2
        )
        # Private display tickets cannot read thumbnails, originals or fit2560.
        # Do not read a second derivative from the HDD just to discard it.
        preview, digest = self.preview(item["asset_id"]) if display is None else ({}, None)
        recipes = ("fit1600", "fit2560") if display is None else (("fit1600",) if display == "detail" else ())
        with measure("manifest"):
            public["renditions"] = {
                name: self.assets.rendition_metadata(item["sha256"], name) for name in recipes
            }
        if digest:
            preview["content_hash"] = digest
        public.update(anchor=item["asset_id"], preview=preview)
        public["media_key"] = checksum(
            {
                "stamp": stamp,
                "api_epoch": self.tokens.api_epoch,
                "origin": checksum(origin),
                "file": public,
                "sha256": item["sha256"],
                "preview_sha256": digest,
            }
        )
        # Media carries only IDs and watermarks, never filters or paths.
        ticket = {
            "stamp": stamp,
            "origin": (
                {
                    "kind": "QUERY",
                    "uses_tags": bool(
                        origin.get("order_by_tags")
                        or origin.get("tag_status")
                        or origin.get("label_presence")
                        or (origin.get("filter_query") or "").strip()
                    ),
                }
                if origin["kind"] == "QUERY"
                else {k: v for k, v in origin.items() if k != "filters"}
            ),
            "expires_at": expires,
            "media_schema_version": 2,
            "file": {
                k: public[k]
                for k in (
                    "asset_id",
                    "file_id",
                    "file_revision",
                    "library_id",
                    "library_revision",
                    "width",
                    "height",
                    "format",
                )
            },
            "sha256": item["sha256"],
            "preview_sha256": digest,
            "renditions": {
                name: {"state": meta["state"], "meta_hash": checksum(meta)}
                for name, meta in public["renditions"].items()
            },
            "variants": ["preview", "fit1600", "fit2560", "original"]
            if original_allowed
            else ["preview", "fit1600", "fit2560"],
        }
        if display:
            require(display != "psd-composite" or item["format"] == "PSD",
                    "NAVIGATION_CONTEXT_INVALID", status=403)
            ticket["variants"] = [display]
        public["media_ticket"] = self.tokens.seal("media", ticket)
        return public

    def qualify(self, origin, ids, original_allowed=False):
        filters = BrowseFilters().model_dump() | {"cursor": None, "limit": 64}
        with self.store.read() as tx:
            stamp = self.stamp(tx, origin)
            if origin["kind"] == "CATALOG":
                filters.update(BrowseFilters.model_validate(origin["filters"]).model_dump())
                rows = self.assets.browse_candidates(tx, filters, ids)["items"]
            elif origin["kind"] == "QUERY":
                result = self.albums.catalog_query.execute(tx, origin, candidate_ids=ids)
                self.albums.catalog_query.verify_result(tx, result)
                rows = result["items"]
            else:
                require(origin["expected_album_revision"] == stamp["album"], "NAVIGATION_STALE")
                if origin["kind"] == "MANUAL_ALBUM":
                    candidates = self.manual.members(
                        tx, origin["album_id"], "VISIBLE", None, 64, candidate_ids=ids
                    )["items"]
                else:
                    album = self.albums.collections.get(tx, origin["album_id"])
                    self.albums.validate_saved(tx, album)
                    result = self.albums.execute(tx, album["definition"], candidate_ids=ids)
                    self.albums.verify_result(tx, result)
                    candidates = [a for a in result["items"] if not a.get("hidden")]
                    filters["library_ids"] = self.albums.scope(tx, album["definition"])[0]
                rows = (
                    candidates
                    if origin["kind"] == "SMART_ALBUM" and album["definition"]["version"] == 3
                    else (
                        self.assets.browse_candidates(tx, filters, [a["asset_id"] for a in candidates])[
                            "items"
                        ]
                        if candidates
                        else []
                    )
                )
        items = [self.present(item, origin, stamp, time.time() + 1800, original_allowed) for item in rows]
        with self.store.read() as tx:
            self.assert_stamp(tx, origin, stamp)
        found = {item["asset_id"] for item in items}
        return {
            "read_revision": checksum(stamp),
            "items": items,
            "unavailable_ids": [i for i in ids if i not in found],
        }

    def open_media(self, ticket):
        value = self.tokens.open(ticket, "media")
        require(
            type(value.get("media_schema_version")) is int and value["media_schema_version"] == 2,
            "MEDIA_TICKET_VERSION_UNSUPPORTED",
            "媒体票据版本已变化，请重新读取浏览资格",
            409,
        )
        return value

    def preparation_input(self, tx, ticket, recipe):
        value = self.open_media(ticket)
        require(not value["stamp"].get("detail"), "NAVIGATION_CONTEXT_INVALID", status=403)
        require(
            recipe in value["variants"] and recipe in {"fit1600", "fit2560"},
            "NAVIGATION_CONTEXT_INVALID",
            status=403,
        )
        self.assert_stamp(tx, value["origin"], value["stamp"])
        self.assets.navigation_file(tx, value["file"], value["sha256"])
        return value["file"], value["sha256"]

    def _psd_composite(self, binding, digest):
        # Several small composites can share the previous single-frame byte budget.
        budget = 32 * 1024**2
        if digest in self.psd_cached:
            self.assets.verify_navigation_source(binding)
            self.psd_cached.move_to_end(digest)
            return self.psd_cached[digest]
        with self.assets.navigation_source(binding) as source:
            data = psd_display_composite(source, 32 * 1024**2)
        self.describe(data)
        while self.psd_cached and (len(self.psd_cached) >= 8 or
                len(data) + sum(map(len, self.psd_cached.values())) > budget):
            self.psd_cached.popitem(last=False)
        if len(data) <= budget:
            self.psd_cached[digest] = data
        return data

    @contextmanager
    def gif_playback(self, ticket):
        value = self.open_media(ticket)
        item = value["file"]
        require(value["stamp"].get("allow_original") and "original" in value["variants"],
                "NAVIGATION_CONTEXT_INVALID", status=403)
        require(item["format"] == "GIF", "MEDIA_DESCRIPTION_INVALID")
        require(item["width"] * item["height"] * 4 <= ORIGINAL_SUPPORTED_BYTES, "MEDIA_RESOURCE_LIMIT")
        require(self.slots.acquire(blocking=False), "MEDIA_BUSY", status=429)
        try:
            with self.store.read() as tx:
                self.assert_stamp(tx, value["origin"], value["stamp"])
                binding = self.assets.navigation_file(tx, item, value["sha256"])
            with self.assets.navigation_source(binding, disk_only=True) as source:
                with source.path.open("rb") as stream:
                    header = stream.read(10)
                require(header[:6] in (b"GIF87a", b"GIF89a")
                        and int.from_bytes(header[6:8], "little") == item["width"]
                        and int.from_bytes(header[8:10], "little") == item["height"], "MEDIA_DESCRIPTION_INVALID")
                with self.store.read() as tx:
                    self.assert_stamp(tx, value["origin"], value["stamp"])
                    self.assets.navigation_file(tx, item, value["sha256"])
                yield source.path
        finally:
            self.slots.release()

    def _needs_fit(self, value):
        item = value["file"]
        # Preserve animation/original semantics. Small images keep the inexpensive
        # transient path. The persistent codec does substantially more work.
        pixels = item["width"] * item["height"]
        if item["format"] in {"GIF", "PSD", "PSB"}:
            return False
        return (pixels > self.max_pixels or pixels >= 16_000_000
                or (item["format"] not in {"JPEG", "WEBP"} and pixels >= 8_000_000))

    def _prepare_fit(self, value, priority):
        with self.store.read() as tx:
            self.assert_stamp(tx, value["origin"], value["stamp"])
            binding = self.assets.navigation_file(tx, value["file"], value["sha256"])
        if priority == "prefetch":
            return  # Initial speculative probe: wait for dwell or foreground promotion.
        sha = value["sha256"]
        spec = self.assets.rendition_recipe("fit1600")

        def generate(guard, on_preview):
            guard()
            with self.assets.navigation_source(binding) as source, preview_guard(guard):
                self.assets.generate_rendition(source, sha, "fit1600", guard, frozen=spec, on_preview=on_preview)

        item = value["file"]
        return self.details.prepare(
            (sha, checksum(spec)), generate, foreground=priority == "foreground",
            defer_encoding=item["width"] * item["height"] <= self.max_pixels,
        )

    def media(self, ticket, variant, *, priority="legacy"):
        value = self.open_media(ticket)
        item = value["file"]
        detail = variant == "detail" or (variant == "psd-composite" and item["format"] == "PSD")
        require(variant in value["variants"] or (detail and "fit1600" in value["variants"]),
                "NAVIGATION_CONTEXT_INVALID", status=403)
        require(not value["stamp"].get("detail") or detail
                or (variant == "original" and value["stamp"].get("allow_original")),
                "NAVIGATION_CONTEXT_INVALID", status=403)
        if variant != "detail":
            # A second composite must not hold the last foreground slot
            # while waiting for the first one to finish decoding.
            composite = variant == "psd-composite"
            if composite:
                with measure("psdqueue"):
                    require(self.psd_lock.acquire(timeout=0.12), "MEDIA_BUSY", status=429)
            try:
                with measure("slot"):
                    require(self.slots.acquire(timeout=0.12 if composite else 0), "MEDIA_BUSY", status=429)
                try:
                    return self._render(value, variant)
                finally:
                    self.slots.release()
            finally:
                if composite:
                    self.psd_lock.release()

        if (priority != "legacy" and self._needs_fit(value)
                and value["renditions"]["fit1600"]["state"] != "READY"):
            try:
                raw = self._prepare_fit(value, priority)
            except PVIError as exc:
                # Optional persistence must not block this foreground image
                # behind a different image's encoder or quota lock. Only use
                # the bounded in-memory path; never duplicate external decodes.
                if (exc.code != "MEDIA_BUSY" or priority != "foreground"
                        or item["format"] not in {"PNG", "JPEG"}
                        or item["width"] * item["height"] > self.max_pixels):
                    raise
            else:
                if raw is None:
                    return None  # Reissue the ticket before reading committed bytes.
                description = self.describe(raw)
                self._validate_join(ticket)
                metadata = canonical(
                    {"asset_id": item["asset_id"], "file_id": item["file_id"], "variant": variant, **description}
                )
                return raw, MIME[description["format"]], metadata

        # Never hand out another ticket's result on the strength of the key.
        key = (value["sha256"], checksum(item), value["renditions"]["fit1600"]["meta_hash"])
        result, joined = self.details.run(
            key, lambda: self._render(value, variant), prefetch=priority in {"prefetch", "adjacent"},
        )
        if joined:
            self._validate_join(ticket)
        return result

    def _validate_join(self, ticket):
        value = self.open_media(ticket)
        with self.store.read() as tx:
            self.assert_stamp(tx, value["origin"], value["stamp"])
            binding = self.assets.navigation_file(tx, value["file"], value["sha256"])
        self.assets.verify_navigation_source(binding)
        with self.store.read() as tx:
            self.assert_stamp(tx, value["origin"], value["stamp"])
            self.assets.navigation_file(tx, value["file"], value["sha256"])

    def _render(self, value, variant):
        item = value["file"]
        with self.store.read() as tx:
            self.assert_stamp(tx, value["origin"], value["stamp"])
            binding = self.assets.navigation_file(tx, item, value["sha256"])
        if variant == "original":
            require(
                item["width"] * item["height"] * 4 <= ORIGINAL_SUPPORTED_BYTES, "MEDIA_RESOURCE_LIMIT",
                "原图尺寸超过查看预算，请使用适屏预览。", 409,
            )
        small_detail_source = (variant == "detail" and item["format"] in {"GIF", "WEBP"}
                               and item["width"] * item["height"] * 4 <= ORIGINAL_SUPPORTED_BYTES
                               and binding["size"] <= ORIGINAL_SUPPORTED_BYTES)
        raw = description = webp_source = None
        # Verify precisely this source copy even for a cached thumbnail. No invalidation writes.
        if variant == "original" or (small_detail_source and item["format"] == "GIF"):
            raw = self.assets.navigation_content(binding)
        elif small_detail_source:
            webp_source = self.assets.navigation_content(binding)
            if animated_webp(webp_source):
                try:
                    description = self.describe(webp_source, allow_animation=True)
                except PVIError as exc:
                    if exc.code != "MEDIA_RESOURCE_LIMIT":
                        raise
                else:
                    raw = webp_source
        elif variant == "psd-composite":
            with measure("composite"):
                raw = self._psd_composite(binding, value["sha256"])
        elif variant != "detail":
            self.assets.verify_navigation_source(binding)
        if variant == "preview":
            raw = self.preview_content(item["asset_id"])
            require(hashlib.sha256(raw).hexdigest() == value["preview_sha256"], "NAVIGATION_STALE")
        if variant == "detail" and raw is None and value["renditions"]["fit1600"]["state"] == "READY":
            try:
                with measure("cached"):
                    cached, current = self.assets.rendition_content(value["sha256"], "fit1600")
                if checksum(current) == value["renditions"]["fit1600"]["meta_hash"]:
                    if webp_source is None:
                        with measure("verify"):
                            self.assets.verify_navigation_source(binding)
                    raw = cached
            except (OSError, PVIError) as exc:
                if isinstance(exc, PVIError) and exc.code not in {"RENDITION_NOT_READY", "RENDITION_CORRUPT"}:
                    raise
        if variant == "detail" and raw is None:
            source_context = (nullcontext(webp_source) if webp_source is not None
                              else self.assets.navigation_source(binding))
            try:
                with (
                    source_context as original_bytes,
                    raster_source(original_bytes, self.max_pixels, 1600) as (source, _, original_size),
                ):
                    if original_size is None:
                        source.draft("RGB", (1600, 1600))
                    image = ImageOps.exif_transpose(source)
                    image.thumbnail((1600, 1600), Image.Resampling.LANCZOS)
                    alpha = "A" in image.getbands() or "transparency" in image.info
                    output = io.BytesIO()
                    if alpha:
                        image.convert("RGBA").save(output, "PNG", compress_level=1,
                                                   icc_profile=image.info.get("icc_profile"))
                    else:
                        image.convert("RGB").save(output, "JPEG", quality=92, subsampling=0,
                                                  icc_profile=image.info.get("icc_profile"))
                    raw = output.getvalue()
            except (OSError, ValueError, Image.DecompressionBombError) as exc:
                raise PVIError("MEDIA_DESCRIPTION_INVALID", "详情预览无法解码", 409) from exc
        if variant in {"fit1600", "fit2560"}:
            meta = value["renditions"][variant]
            require(meta["state"] == "READY", "RENDITION_NOT_READY", "屏幕预览尚未准备", 409)
            raw, current = self.assets.rendition_content(value["sha256"], variant)
            require(checksum(current) == meta["meta_hash"], "NAVIGATION_STALE")
        require(len(raw) <= 32 * 1024**2, "MEDIA_RESOURCE_LIMIT")
        description = description or self.describe(
            raw, allow_animation=variant == "original" or (small_detail_source and item["format"] == "GIF"),
        )
        expected = (
            current
            if variant in {"fit1600", "fit2560"}
            else description  # preview bytes already matched the signed digest
            if variant in {"preview", "detail", "psd-composite"}
            else item
        )
        # Original EXIF orientation can swap display dimensions; pixel count remains identical.
        require(
            description["format"] == expected["format"]
            and (description["width"], description["height"])
            in {(expected["width"], expected["height"]), (expected["height"], expected["width"])}
            if variant == "original"
            else all(description[k] == expected[k] for k in description),
            "MEDIA_DESCRIPTION_INVALID",
        )
        with self.store.read() as tx:
            self.assert_stamp(tx, value["origin"], value["stamp"])
            self.assets.navigation_file(tx, item, value["sha256"])
        metadata = canonical(
            {"asset_id": item["asset_id"], "file_id": item["file_id"], "variant": variant, **description}
        )
        return raw, MIME[description["format"]], metadata
