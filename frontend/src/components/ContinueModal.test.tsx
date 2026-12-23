import { act, create, type ReactTestRenderer } from "react-test-renderer";
import { afterEach, expect, it, vi } from "vitest";

import { continueScan, type Scan } from "../lib/api";
import ContinueModal from "./ContinueModal";

const navigate = vi.hoisted(() => vi.fn());
vi.mock("react-router-dom", () => ({ useNavigate: () => navigate }));
vi.mock("../lib/auth", () => ({ useAuth: () => ({ user: { id: 1 } }) }));
vi.mock("../lib/api", () => ({ continueScan: vi.fn(), errorMessage: String }));
vi.mock("framer-motion", () => ({
  motion: { div: "div", p: "p" }, AnimatePresence: ({ children }: { children: unknown }) => children,
}));

let page: ReactTestRenderer;
afterEach(() => {
  act(() => page.unmount());
  vi.unstubAllGlobals();
});

it("keeps the new-scan checkbox during a refresh and opens the new history after an error", async () => {
  vi.stubGlobal("window", { addEventListener() {}, removeEventListener() {} });
  const scan = { id: 7, user_id: 1, status: "failed", runner_kind: "mock", max_budget: null, cost: 0.3 } as Scan;
  const onContinued = vi.fn();
  const render = () => <ContinueModal open scan={{ ...scan }} onClose={vi.fn()} onContinued={onContinued} />;
  vi.mocked(continueScan).mockResolvedValue({ ...scan, id: 8 });

  act(() => { page = create(render()); });
  act(() => page.root.findByProps({ type: "checkbox" }).props.onChange({ target: { checked: true } }));
  act(() => page.update(render()));
  expect(page.root.findByProps({ type: "checkbox" }).props.checked).toBe(true);
  await act(async () => page.root.findByType("form").props.onSubmit({ preventDefault() {} }));
  expect(continueScan).toHaveBeenCalledWith(7, expect.objectContaining({ as_new_scan: true, instruction: null }));
  expect(navigate).toHaveBeenCalledWith("/scans/8");
  expect(onContinued).not.toHaveBeenCalled();
});
