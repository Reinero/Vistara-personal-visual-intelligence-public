import { useEffect, useState, useRef } from "react";
import { ImageOff } from "lucide-react";
import { imageBlob } from "./api";
export function PrivateImage({
  assetId,
  original = false,
  alt,
  onReady,
}: {
  assetId: string;
  original?: boolean;
  alt: string;
  onReady?: (ready: boolean) => void;
}) {
  const readyCallback = useRef(onReady);
  readyCallback.current = onReady;
  const [source, setSource] = useState("");
  const [failed, setFailed] = useState(false);
  useEffect(() => {
    const controller = new AbortController();
    let url = "";
    let disposed = false;
    setSource("");
    readyCallback.current?.(false);
    setFailed(false);
    imageBlob(
      `/api/assets/${assetId}/${original ? "content" : "thumbnail"}`,
      controller.signal,
    )
      .then((value) => {
        url = value;
        if (disposed) URL.revokeObjectURL(url);
        else setSource(value);
      })
      .catch(() => {
        if (!disposed) setFailed(true);
      });
    return () => {
      disposed = true;
      controller.abort();
      if (url) URL.revokeObjectURL(url);
    };
  }, [assetId, original]);
  if (failed)
    return (
      <div className="image-placeholder">
        <ImageOff size={24} />
        <span>{original ? "原图暂不可用" : "缩略图暂不可用"}</span>
      </div>
    );
  return source ? (
    <img
      src={source}
      alt={alt}
      onLoad={() => readyCallback.current?.(true)}
      onError={() => {
        setFailed(true);
        readyCallback.current?.(false);
      }}
    />
  ) : (
    <div className="image-placeholder skeleton">加载图片…</div>
  );
}
