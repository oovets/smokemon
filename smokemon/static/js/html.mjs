// @ts-check
// One place that knows where the vendored UI runtime lives. Every other module imports from here,
// so swapping or upgrading Preact (scripts/vendor-preact.sh) touches only this file.
import { Component, Fragment, h, render } from "../vendor/preact.mjs";
import { useEffect, useRef, useState } from "../vendor/hooks.mjs";
import htm from "../vendor/htm.mjs";

/** Tagged template that builds Preact elements: html`<b>${text}</b>`. Text is escaped. */
export const html = htm.bind(h);
export { Component, Fragment, h, render, useEffect, useRef, useState };
