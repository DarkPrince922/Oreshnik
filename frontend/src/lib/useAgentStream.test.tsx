import { act, create, type ReactTestRenderer } from "react-test-renderer";
import { afterEach, expect, it, vi } from "vitest";

import { notifyUnauthorized } from "./api";
import { useAgentStream } from "./useAgentStream";

vi.mock("./api", () => ({ apiWsUrl: (path: string) => path, notifyUnauthorized: vi.fn() }));

afterEach(() => {
  vi.unstubAllGlobals();
  vi.clearAllMocks();
});

it.each([4404, 4401])("distinguishes a missing chat from an expired login (%i)", (code) => {
  const socket = { close: vi.fn(), onclose: (_event: { code: number }) => {} };
  vi.stubGlobal("WebSocket", vi.fn(() => socket));
  const refresh = vi.fn();
  function Chat() {
    useAgentStream(7, refresh);
    return null;
  }
  let page: ReactTestRenderer;
  act(() => { page = create(<Chat />); });
  act(() => socket.onclose({ code }));
  expect(refresh).toHaveBeenCalledTimes(code === 4404 ? 1 : 0);
  expect(notifyUnauthorized).toHaveBeenCalledTimes(code === 4401 ? 1 : 0);
  act(() => page.unmount());
});
