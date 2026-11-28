import type { Page } from "@playwright/test";

export type ObserverMode =
  "default" | "zero-body-retention" | "network-disabled";
type PrimarySession = {
  _sessionId: string;
  send(method: string, params?: object): Promise<any>;
  on(event: string, listener: (event: any) => void): void;
  off(event: string, listener: (event: any) => void): void;
};
type LocalPage = {
  _connection: {
    toImpl?: (page: Page) => {
      delegate: {
        _mainFrameSession: { _client: PrimarySession };
        _networkManager: { _sessions: Map<PrimarySession, unknown> };
      };
    };
  };
};
/** Test-only local Playwright bridge. Not a public API, and deliberately fails closed remotely. */
export async function configureObserver(page: Page, mode: ObserverMode) {
  const connection = (page as unknown as LocalPage)._connection;
  if (!connection?.toImpl)
    throw new Error("Local in-process Playwright toImpl bridge unavailable");
  const impl = connection.toImpl(page),
    primary = impl.delegate._mainFrameSession._client;
  if (
    !primary?._sessionId ||
    !impl.delegate._networkManager._sessions.has(primary)
  )
    throw new Error(
      "Could not verify Playwright's existing primary Network session",
    );
  const parameters =
    mode === "zero-body-retention"
      ? { maxTotalBufferSize: 0, maxResourceBufferSize: 0 }
      : null;
  if (parameters) await primary.send("Network.enable", parameters);
  if (mode === "network-disabled") await primary.send("Network.disable");
  return {
    primary,
    evidence: {
      mode,
      parameters,
      command:
        mode === "network-disabled"
          ? "Network.disable"
          : mode === "zero-body-retention"
            ? "Network.enable"
            : "unchanged",
      primarySessionId: primary._sessionId,
      networkManagerSessions: impl.delegate._networkManager._sessions.size,
      bridge:
        "page._connection.toImpl(page).delegate._mainFrameSession._client",
      maxPostDataSizeUnchanged: true,
      limitation:
        "Private local Playwright API; only the verified current primary session is configured. New targets require separate configuration. Does not change application HTTP/Blob caches. Network.disable also clears Network-agent settings such as injected headers; page fetch must supply its own authentication.",
    },
  };
}
