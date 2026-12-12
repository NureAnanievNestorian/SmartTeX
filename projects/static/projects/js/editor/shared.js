// Use the editor's layout and CodeMirror without starting any owner-only services.
import { initResizeHandles, updateLineCol } from "./ui.js";

const byId = id => document.getElementById(id);
const shell = document.querySelector(".editor-shell");
const {file, lang, pdf} = byId("share-config").dataset;
const canNavigate = [
  ".e-mobile-workspace-btn:not([data-mobile-panel=assistant])",
  ".e-side-opener", ".e-rail-action-btn", "[data-line]", "#sb-wrap-toggle",
].join(",");
for (const control of shell.querySelectorAll("button,input,select,textarea")) {
  if (!control.matches(canNavigate)) control.disabled = true;
}
for (const link of shell.querySelectorAll("a")) {
  if (link.matches(".e-file-btn, [download]")) continue;
  if (pdf === "yes" && link.matches("#download-pdf,#open-pdf")) {
    link.href = "?preview";
  } else {
    link.removeAttribute("href");
    link.setAttribute("aria-disabled", "true");
  }
}
byId("current-file-label").textContent = file;
byId("save-hint").textContent = "Лише перегляд";
byId("sb-lang").textContent = lang;
byId("sb-compile").textContent = "Лише перегляд";
shell.querySelector(".e-pdf-label").textContent = "Перегляд PDF";
const panels = shell.querySelectorAll("button[data-mobile-panel]");
function showPanel(name) {
  shell.dataset.mobilePanel = name;
  for (const button of panels) button.classList.toggle("active", button.dataset.mobilePanel === name);
}
for (const button of panels) button.onclick = () => showPanel(button.dataset.mobilePanel);
showPanel("editor");
initResizeHandles();

const fallback = shell.querySelector(".shared-source");
const wrap = byId("sb-wrap-toggle");
wrap.disabled = true;
if (fallback) {
  const source = fallback.textContent;
  try {
    const cm = await import("./cm.js");
    cm.setReadOnly(true);
    const view = cm.initCodeMirror(byId("cm-editor"), () => {}, () => updateLineCol(view));
    cm.activateTab(file, source, file);
    fallback.remove();
    wrap.disabled = false;
    wrap.onclick = () => {
      cm.setLineWrapping(!cm.isLineWrappingEnabled());
      wrap.classList.toggle("active", cm.isLineWrappingEnabled());
      wrap.setAttribute("aria-pressed", String(cm.isLineWrappingEnabled()));
    };
    for (const button of shell.querySelectorAll("[data-line]")) {
      button.onclick = () => { showPanel("editor"); cm.jumpToLine(Number(button.dataset.line)); };
    }
  } catch {
    // Preserve readable source even if the external CodeMirror modules are unavailable.
    byId("cm-editor").replaceChildren(fallback);
    for (const button of shell.querySelectorAll("[data-line]")) button.disabled = true;
  }
}
