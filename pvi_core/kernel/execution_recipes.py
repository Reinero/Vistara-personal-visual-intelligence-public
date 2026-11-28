"""Versioned execution identity for complete model outputs."""

from pvi_core.kernel.tag_types import checksum, require

CPU_FALLBACK_MAX_IMAGES = 24
FALLBACK_ERRORS = frozenset({"MODEL_GPU_UNAVAILABLE", "PREDICTOR_RESOURCE_EXHAUSTED", "MODEL_GPU_PRESSURE"})


def validate_recipe(recipe, fingerprint):
    fields = {
        "version",
        "fingerprint",
        "device",
        "provider",
        "dtype",
        "placement",
        "runtime_versions",
        "adapter_revision",
        "runtime_parameters",
    }
    code = "MODEL_EXECUTION_RECIPE_INVALID"
    require(isinstance(recipe, dict) and set(recipe) == fields, code)
    require(type(recipe["version"]) is int and recipe["version"] == 1, code)
    require(recipe["fingerprint"] == fingerprint, code)
    require(
        isinstance(fingerprint, str)
        and len(fingerprint) == 64
        and all(c in "0123456789abcdef" for c in fingerprint),
        code,
    )
    require(
        (recipe["device"], recipe["placement"])
        in (
            ("cpu", "CPU_ONLY"),
            ("cuda:0", "GPU_ONLY"),
            ("cuda:0", "MIXED"),
        ),
        code,
    )
    require(
        recipe["dtype"] in ("float32", "float16", "bfloat16")
        and (recipe["device"] != "cpu" or recipe["dtype"] == "float32"),
        code,
    )
    require(
        all(
            isinstance(recipe[field], str) and bool(recipe[field].strip())
            for field in ("provider", "adapter_revision")
        ),
        code,
    )
    versions = recipe["runtime_versions"]
    require(
        isinstance(versions, dict)
        and bool(versions)
        and all(isinstance(v, str) and bool(v.strip()) for v in versions.values()),
        code,
    )
    params = recipe["runtime_parameters"]
    require(isinstance(params, dict) and all(type(v) in (str, int, bool) for v in params.values()), code)
    return checksum(recipe)


def validate_device_state(frozen, state):
    plan = frozen.get("device_execution")
    code = "MODEL_EXECUTION_STATE_INVALID"
    if plan is None:
        require(state is None, code)
        return
    require(
        isinstance(plan, dict) and set(plan) == {"policy", "recipes", "initial_device", "initial_reason"},
        code,
    )
    recipes, policy, initial = plan["recipes"], plan["policy"], plan["initial_device"]
    require(policy in ("AUTO", "GPU_ONLY", "CPU_ONLY") and initial in ("gpu", "cpu"), code)
    require(policy == "AUTO" or policy == ("GPU_ONLY" if initial == "gpu" else "CPU_ONLY"), code)
    require(
        isinstance(recipes, dict) and set(recipes) == ({"gpu", "cpu"} if policy == "AUTO" else {initial}),
        code,
    )
    require(isinstance(state, dict) and state["fingerprint"] == frozen["fingerprint"], code)
    reason, aid = state["fallback_reason"], state["fallback_asset_id"]
    expected_initial_reason = "MODEL_GPU_UNAVAILABLE" if policy == "AUTO" and initial == "cpu" else None
    require(plan["initial_reason"] == expected_initial_reason, code)
    if aid is not None:
        require(
            policy == "AUTO"
            and initial == "gpu"
            and reason in FALLBACK_ERRORS
            and aid in {item["asset_id"] for item in frozen["assets"]}
            and state["active_recipe_id"] == recipes["cpu"],
            code,
        )
    else:
        require(reason == expected_initial_reason and state["active_recipe_id"] == recipes[initial], code)
