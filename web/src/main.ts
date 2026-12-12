import { mount } from "svelte";
import "./app.css";
import App from "./App.svelte";
import { keptSize } from "$lib/api";
import { theme } from "$lib/theme.svelte";

theme.apply();
mount(App, { target: document.getElementById("app")! });
// Read by screens/session-expiry.spec.ts: whether the remembered reads were dropped. A count, nothing private.
Object.assign(window, { __domKeptSize: keptSize });
