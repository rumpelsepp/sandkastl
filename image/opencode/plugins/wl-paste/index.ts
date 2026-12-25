import { Plugin } from "@opencode/plugin"

// opencode finds plugins in /etc/opencode through its server only, so the TUI part needs this one
export default Plugin.define({ id: "sandkastl.wl-paste", setup() {} })
