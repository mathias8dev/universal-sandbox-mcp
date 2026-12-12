import assert from "node:assert/strict";
import { readFile } from "node:fs/promises";
import { resolve } from "node:path";
import { pathToFileURL } from "node:url";

const [bundlePath, playwrightPath] = process.argv.slice(2);
if (!bundlePath || !playwrightPath) throw new Error("Pass the HTML bundle and the Playwright module");
const html = await readFile(bundlePath, "utf8");
const { chromium } = await import(pathToFileURL(resolve(playwrightPath)).href);
const browser = await chromium.launch({
  executablePath: process.env.MCP_STORAGE_TEST_CHROMIUM,
});

async function view(configured) {
  const page = await browser.newPage();
  page.setDefaultTimeout(7500);
  const errors = [];
  const calls = [];
  const links = [];
  let copyRequested = false;
  let copyCompleted = false;
  let statusPolls = 0;
  page.on("pageerror", error => errors.push(error.stack ?? error.message));
  const manifest = {
    title: "Universal Sandbox files",
    sources: [
      {
        id: "local", label: "Local", kind: "files", root_label: "/workspace", available: true,
        list_tool: "list_files", read_tool: "read_file", download_tool: "publish_artifact",
        download_args: { ttl_seconds: 300, mode: "https" },
      },
      {
        id: "cloud", label: "Cloud", kind: "catalog", root_label: "Backblaze B2", prefix: "storage_",
        available: configured, unavailable: "Cloud files appear here once Backblaze B2 is configured.",
        actions: configured ? ["list_files", "file_info", "download_file"] : [],
      },
    ],
    copies: configured ? [{
      source: "local", destination: "cloud",
      submit_tool: "copy_workspace_file_to_cloud", status_tool: "cloud_copy_status",
    }] : [],
  };
  try {
    await page.route("https://files.test/", route => route.fulfill({
      contentType: "text/html",
      body: "<!doctype html><iframe title='File explorer' sandbox='allow-scripts' style='width:100%;height:800px'></iframe>",
    }));
    await page.exposeFunction("callFileTool", ({ name, arguments: args }) => {
      calls.push({ name, args });
      const result = structuredContent => ({ content: [], structuredContent });
      if (name === "list_files") {
        assert.equal(args.limit, 100);
        if (args.path === ".") {
          return result({
            entries: [{ path: "Projects", name: "Projects", type: "directory", size: 0 }], total: 1, next_offset: 1,
          });
        }
        assert.equal(args.path, "Projects");
        const files = [
          { path: "Projects/link.txt", name: "link.txt", type: "symlink", size: 5 },
          { path: "Projects/workspace-only.txt", name: "workspace-only.txt", type: "file", size: 19 },
        ];
        return result({ entries: files.slice(args.offset, args.offset + 1), total: files.length, next_offset: args.offset + 1 });
      }
      if (name === "read_file") {
        assert.equal(args.path, "Projects/workspace-only.txt");
        return result({ data: "Current runner file", eof: true });
      }
      if (name === "publish_artifact") {
        assert.deepEqual(args, { path: "Projects/workspace-only.txt", ttl_seconds: 300, mode: "https" });
        return result({ url: "https://downloads.test/workspace-artifact" });
      }
      if (name === "copy_workspace_file_to_cloud" || name === "cloud_copy_status") {
        assert(configured);
        assert.equal(args.path, "Projects/workspace-only.txt");
        if (name === "copy_workspace_file_to_cloud") copyRequested = true;
        if (!copyRequested) return result({ copy: null });
        if (name === "cloud_copy_status" && ++statusPolls > 1) copyCompleted = true;
        return result({ copy: {
          path: args.path,
          state: copyCompleted ? "copied" : "copying",
          size: 19,
          received: copyCompleted ? 19 : 6,
          sha256: copyCompleted ? "b".repeat(64) : null,
          error: null,
        } });
      }
      if (name === "storage_list_files") {
        assert(configured);
        const files = [];
        const directories = [];
        if (args.directory === "") {
          directories.push("Archives");
          if (copyCompleted) directories.push("Projects");
        } else if (args.directory === "Archives" || (args.directory === "Projects" && copyCompleted)) {
          const fromWorkspace = args.directory === "Projects";
          files.push({
            path: fromWorkspace ? "Projects/workspace-only.txt" : "Archives/b2-only.txt",
            sha256: (fromWorkspace ? "b" : "a").repeat(64),
            size: fromWorkspace ? 19 : 3,
            stored_size: fromWorkspace ? 19 : 3,
            codec: "raw",
            archived: false,
            remote: true,
            metadata: {},
          });
        }
        return result({ files, directories, next_cursor: null });
      }
      throw new Error("Unexpected file tool " + name);
    });
    await page.exposeFunction("recordDownloadLink", url => { links.push(url); });
    await page.goto("https://files.test/");
    await page.evaluate(({ html, manifest }) => {
      const frame = document.querySelector("iframe");
      window.addEventListener("message", async ({ data, source }) => {
        if (source !== frame.contentWindow) return;
        const send = payload => frame.contentWindow.postMessage({ jsonrpc: "2.0", ...payload }, "*");
        if (data.method === "ui/initialize") {
          send({ id: data.id, result: {
            protocolVersion: data.params.protocolVersion,
            hostInfo: { name: "File explorer browser test", version: "1.0.0" },
            hostCapabilities: { serverTools: {}, openLinks: {} },
            hostContext: {},
          } });
        } else if (data.method === "ui/notifications/initialized") {
          send({ method: "ui/notifications/tool-result", params: {
            content: [], structuredContent: manifest,
          } });
        } else if (data.method === "tools/call") {
          send({ id: data.id, result: await window.callFileTool(data.params) });
        } else if (data.method === "ui/open-link") {
          await window.recordDownloadLink(data.params.url);
          send({ id: data.id, result: {} });
        }
      });
      frame.srcdoc = html;
    }, { html, manifest });

    const frame = page.frameLocator("iframe");
    const localGrid = frame.getByRole("grid", { name: "Local files and folders" });
    await localGrid.getByText("Projects", { exact: true }).dblclick();
    const details = frame.getByRole("complementary", { name: "Local file details" });
    await localGrid.getByText("link.txt", { exact: true }).click();
    await details.getByText("Symbolic link", { exact: true }).waitFor();
    assert.equal(await details.getByRole("button", { name: "Download", exact: true }).count(), 0);
    await details.getByRole("button", { name: "Close details" }).click();
    await frame.getByRole("button", { name: "Load more" }).click();
    const local = localGrid.getByText("workspace-only.txt", { exact: true });
    await local.click();
    await frame.getByRole("button", { name: "Preview", exact: true }).click();
    await frame.getByText("Current runner file", { exact: true }).waitFor();
    assert(calls.every(({ name }) => !name.startsWith("storage_")));
    await frame.getByRole("button", { name: "Download", exact: true }).click();
    await frame.locator("button:enabled").getByText("Download", { exact: true }).waitFor();
    assert.deepEqual(links, ["https://downloads.test/workspace-artifact"]);

    const cloud = frame.getByRole("button", { name: "Cloud", exact: true });
    await cloud.click();
    await localGrid.waitFor({ state: "hidden" });
    const cloudGrid = frame.getByRole("grid", { name: "Cloud files and folders", exact: true });
    if (configured) {
      await cloudGrid.getByText("Archives", { exact: true }).dblclick();
      await cloudGrid.getByText("b2-only.txt", { exact: true }).waitFor();
    } else {
      await frame.getByRole("heading", { name: "Cloud storage unavailable" }).waitFor();
      assert(calls.every(({ name }) => !name.startsWith("storage_")));
    }

    await frame.getByRole("button", { name: "Local", exact: true }).click();
    const more = frame.getByRole("button", { name: "Load more" });
    await localGrid.getByText("link.txt", { exact: true }).waitFor();
    if (await more.isVisible()) await more.click();
    await local.waitFor();
    if (!await details.isVisible()) await local.click();
    await details.getByRole("button", { name: "Preview", exact: true }).click();
    await frame.getByText("Current runner file", { exact: true }).waitFor();
    if (configured) {
      await cloud.click();
      await cloudGrid.getByText("b2-only.txt", { exact: true }).waitFor();
      assert(!await local.isVisible());
      await frame.getByRole("button", { name: "Local", exact: true }).click();
      await localGrid.getByText("link.txt", { exact: true }).waitFor();
      if (await more.isVisible()) await more.click();
      await local.click();
      await frame.getByRole("button", { name: "Copy to Cloud", exact: true }).click();
      await frame.getByText("Copied to Cloud", { exact: true }).waitFor();
      await frame.getByRole("button", { name: "Open Cloud folder", exact: true }).click();
      await cloudGrid.getByText("workspace-only.txt", { exact: true }).waitFor();
      assert.equal(calls.filter(({ name }) => name === "copy_workspace_file_to_cloud").length, 1);
    } else {
      assert.equal(await frame.getByRole("button", { name: "Copy to Cloud", exact: true }).count(), 0);
    }
    assert.deepEqual(errors, []);
  } catch (error) {
    console.error(JSON.stringify({calls,errors}));
    console.error(await page.frameLocator("iframe").locator("body").ariaSnapshot());
    throw error;
  } finally {
    await page.close();
  }
}

try {
  await view(true);
  await view(false);
  console.log("2 Chromium scenarios passed: copy to Cloud, independent location history and unconfigured Cloud");
} finally {
  await browser.close();
}
