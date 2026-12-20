// Serialize Preact elements to HTML in Node, so the dashboard's pure render functions can be
// asserted on without a browser. Covers what the dashboard uses: elements, text, arrays,
// fragments, attribute values and function components without hooks.
import { Fragment } from "../../smokemon/static/vendor/preact.mjs";

const VOID = new Set(["area", "base", "br", "col", "embed", "hr", "img", "input", "link", "meta", "source", "track", "wbr"]);
const escText = s => String(s).replace(/[&<>]/g, c => ({"&": "&amp;", "<": "&lt;", ">": "&gt;"}[c]));
const escAttr = s => escText(s).replace(/"/g, "&quot;");

export function toHTML(node) {
  if (node == null || typeof node === "boolean") return "";
  if (Array.isArray(node)) return node.map(toHTML).join("");
  if (typeof node !== "object") return escText(node);
  const { type, props } = node;
  if (type === Fragment) return toHTML(props.children);
  if (typeof type === "function") return toHTML(type(props));
  let attrs = "";
  for (const [name, value] of Object.entries(props)) {
    if (name === "children" || name === "key" || name === "ref" || /^on[A-Z]/.test(name)) continue;
    if (value == null || value === false) continue;
    const attr = name === "className" ? "class" : name;
    attrs += value === true ? ` ${attr}` : ` ${attr}="${escAttr(value)}"`;
  }
  if (VOID.has(type)) return `<${type}${attrs}>`;
  return `<${type}${attrs}>${toHTML(props.children)}</${type}>`;
}
