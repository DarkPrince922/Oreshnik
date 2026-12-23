import { afterEach, beforeEach, expect, it, vi } from "vitest";
import { act, create, type ReactTestRenderer } from "react-test-renderer";
import LLMProfiles from "./LLMProfiles";
import { fetchModels, updateProfile } from "../lib/api";

vi.mock("framer-motion", () => ({
  motion: { div: "div", p: "p" }, AnimatePresence: ({ children }: { children: unknown }) => children,
}));

vi.mock("../lib/api", () => ({
  listProfiles: async () => [1, 2].map((id) => ({
    id, name: "Profile " + id, provider: "custom", model: "default",
    models: ["original-" + id], base_url: "https://provider-" + id + ".invalid/v1",
  })),
  listPresets: async () => [{provider: "custom", label: "Custom", suggestions: []}],
  fetchModels: vi.fn(),
  updateProfile: vi.fn(),
  errorMessage: () => "Request failed",
}));

let page: ReactTestRenderer;

beforeEach(async () => {
  vi.resetAllMocks();
  vi.stubGlobal("window", {addEventListener() {}, removeEventListener() {}});
  await act(async () => { page = create(<LLMProfiles />); });
});

afterEach(() => {
  act(() => page.unmount());
  vi.unstubAllGlobals();
});

function click(label: string, index = 0) {
  const button = page.root.findAllByType("button").filter((b) => b.children.includes(label))[index];
  expect(button.props.disabled).toBeFalsy();
  return button.props.onClick();
}

async function save() {
  await act(async () => page.root.findByType("form").props.onSubmit({preventDefault() {}}));
  return vi.mocked(updateProfile).mock.calls[0];
}

it("does not erase models after a successful refresh followed by an error", async () => {
  vi.mocked(fetchModels)
    .mockResolvedValueOnce({models: ["one", "two"], saved: true})
    .mockRejectedValueOnce(new Error("offline"));
  await act(async () => click("Изменить"));
  await act(async () => click("Загрузить модели"));
  await act(async () => click("Загрузить модели"));
  const [id, patch] = await save();
  expect(id).toBe(1);
  expect(patch.models ?? ["one", "two"]).toEqual(["one", "two"]);
});

it("ignores an earlier request when another profile is open", async () => {
  let finish!: () => void;
  vi.mocked(fetchModels).mockReturnValueOnce(new Promise((resolve) => {
    finish = () => resolve({models: ["from-first-profile"], saved: true});
  }));
  await act(async () => click("Изменить", 0));
  act(() => { void click("Загрузить модели"); });
  await act(async () => click("Отмена"));
  await act(async () => click("Изменить", 1));
  await act(async () => finish());
  const [id, patch] = await save();
  expect(id).toBe(2);
  expect(patch.models ?? ["original-2"]).toEqual(["original-2"]);
});
