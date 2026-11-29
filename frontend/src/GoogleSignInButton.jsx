import { useEffect, useRef, useState } from "react";
import { useT } from "./i18n.js";

const CLIENT_ID = (import.meta.env?.VITE_GOOGLE_CLIENT_ID || "").trim();
let gisScriptPromise;

function loadGoogleIdentityServices() {
  if (window.google?.accounts?.id) return Promise.resolve();
  if (!gisScriptPromise) {
    gisScriptPromise = new Promise((resolve, reject) => {
      const script = document.createElement("script");
      script.src = "https://accounts.google.com/gsi/client";
      script.async = true;
      script.defer = true;
      script.onload = resolve;
      script.onerror = () => reject(new Error("Google Identity Services failed to load"));
      document.head.appendChild(script);
    }).catch((error) => {
      gisScriptPromise = null;
      throw error;
    });
  }
  return gisScriptPromise;
}

export default function GoogleSignInButton({
  onCredential,
  text = "continue_with",
  disabled = false,
}) {
  const t = useT();
  const targetRef = useRef(null);
  const callbackRef = useRef(onCredential);
  const [loadError, setLoadError] = useState(false);
  callbackRef.current = onCredential;

  useEffect(() => {
    const target = targetRef.current;
    if (!CLIENT_ID || !target) return undefined;
    let active = true;
    loadGoogleIdentityServices()
      .then(() => {
        if (!active) return;
        window.google.accounts.id.initialize({
          client_id: CLIENT_ID,
          callback: (response) => {
            if (response.credential) callbackRef.current(response.credential);
          },
          auto_select: false,
        });
        window.google.accounts.id.renderButton(target, {
          theme: "outline",
          size: "large",
          shape: "rectangular",
          text,
          width: 320,
        });
      })
      .catch(() => {
        if (active) setLoadError(true);
      });

    return () => {
      active = false;
      target.replaceChildren();
    };
  }, [text]);

  if (!CLIENT_ID) {
    return <p className="sb-google-config" role="status">{t("landing").googleSetup}</p>;
  }

  return (
    <div className={"sb-google-button" + (disabled ? " disabled" : "")} aria-disabled={disabled}>
      <div ref={targetRef} />
      {loadError && <p className="sb-google-config" role="alert">{t("landing").googleLoadFailed}</p>}
    </div>
  );
}
