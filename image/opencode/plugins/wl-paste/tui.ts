import { mkdtemp } from "node:fs/promises"
import { tmpdir } from "node:os"
import { join } from "node:path"
import { Plugin } from "@opencode/plugin/tui"

// Ctrl+V through wl-paste: opencode's own clipboard reader fails on GNOME ("not supported on
// this system"), which has no data-control; wl-paste works without.
async function wlPaste(...args: string[]) {
  const proc = Bun.spawn(["wl-paste", ...args], { stdout: "pipe", stderr: "pipe" })
  const [data, error, code] = await Promise.all([
    new Response(proc.stdout).bytes(),
    new Response(proc.stderr).text(),
    proc.exited,
  ])
  if (code !== 0) throw new Error(error.trim() || `wl-paste: exit ${code}`)
  return data
}

export default Plugin.define({
  id: "sandkastl.wl-paste",
  setup(context) {
    async function paste() {
      try {
        const types = new TextDecoder().decode(await wlPaste("--list-types")).split("\n")
        let data: Uint8Array
        if (types.includes("image/png")) {
          // a pasted path to an image becomes an attachment
          const path = join(await mkdtemp(join(tmpdir(), "wl-paste-")), "clipboard.png")
          await Bun.write(path, await wlPaste("--type", "image/png"))
          data = new TextEncoder().encode(path)
        } else {
          data = await wlPaste("--no-newline", "--type", "text")
        }
        context.renderer.keyInput.processPaste(data)
      } catch (error) {
        context.ui.toast.show({ title: "wl-paste", message: String(error), variant: "error" })
      }
    }
    context.keymap.layer(() => ({
      mode: "global",
      priority: 10,
      commands: [{ id: "sandkastl.wl-paste", title: "Paste with wl-paste", bind: "ctrl+v", run: paste }],
    }))
  },
})
