import { afterEach, expect, test, vi } from "vitest";

import { getAPIClient } from "@/core/api/api-client";

vi.mock("@/core/static-mode", () => ({ isStaticWebsiteOnly: () => true }));

afterEach(() => {
  vi.unstubAllGlobals();
});

test("static thread updates return the thread unless minimal output is requested", async () => {
  vi.stubGlobal(
    "fetch",
    vi.fn(async () => Response.json({ created_at: "2026-01-01T00:00:00Z" })),
  );
  const { threads } = getAPIClient();
  await expect(threads.update("demo")).resolves.toMatchObject({
    thread_id: "demo",
  });
  await expect(
    threads.update("demo", { returnMinimal: true }),
  ).resolves.toBeUndefined();
});
