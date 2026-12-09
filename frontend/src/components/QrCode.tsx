import { useMemo, useState } from "react";
import { renderSVG } from "uqr";

import { cn } from "../lib/cn";

const PANEL_LOGO = "/admin/favicon.svg";

/**
 * Always dark on white, whatever the theme, so every phone camera reads it. A logo in the middle
 * hides about 4 % of the code, which the highest error correction level absorbs; when it cannot be
 * loaded, the logo of the panel takes its place.
 */
export function QrCode({ value, label, logo, className }: { value: string; label: string; logo?: string; className?: string }) {
  const [logoFailed, setLogoFailed] = useState(false);
  const source = useMemo(
    () => `data:image/svg+xml;utf8,${encodeURIComponent(renderSVG(value, { border: 2, ecc: logo ? "H" : "M", whiteColor: "#ffffff", blackColor: "#111111" }))}`,
    [value, logo],
  );
  const code = (
    <img
      src={source}
      alt={label}
      className={cn("size-48 max-w-none shrink-0 rounded-2xl border border-border bg-white p-2 [image-rendering:pixelated]", className)}
    />
  );
  if (!logo) return code;
  return (
    <span className="relative inline-flex shrink-0">
      {code}
      <span className="absolute inset-0 flex items-center justify-center">
        <img
          src={logoFailed ? PANEL_LOGO : logo}
          alt=""
          onError={() => setLogoFailed(true)}
          className="size-[22%] rounded-md bg-white object-cover p-[1%] ring-[3px] ring-white"
        />
      </span>
    </span>
  );
}
