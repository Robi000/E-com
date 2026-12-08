import { messages } from "./messages.js";

const drawer = document.querySelector("[data-app-drawer]");

if (drawer && typeof drawer.showModal === "function") {
  const header = drawer.querySelector("[data-drawer-title]");
  const body = drawer.querySelector("[data-drawer-body]");
  const close = drawer.querySelector("[data-drawer-close]");
  const owner = Math.random().toString(36);
  const pageTitle = document.title;
  let request;
  let opener;

  function drawerHistory() {
    const state = history.state?.tuluDrawer;
    return state?.owner === owner ? state : null;
  }

  function show() {
    if (drawer.open) return;
    drawer.showModal();
    document.body.classList.add("drawer-open");
    close.focus();
  }

  function hide() {
    request?.abort();
    drawer.close();
    document.body.classList.remove("drawer-open");
    document.title = pageTitle;
    body.replaceChildren();
    opener?.focus();
    opener = null;
  }

  function dismiss() {
    const state = drawerHistory();
    if (state) history.go(-state.depth);
    else hide();
  }

  function notice(message, url) {
    const status = document.createElement("p");
    status.className = "notice";
    status.setAttribute("role", "status");
    status.textContent = message;
    if (url) {
      const link = document.createElement("a");
      link.href = url;
      link.textContent = messages.openFullPage;
      status.append(" ", link);
    }
    body.replaceChildren(status);
  }

  function display(page, url, title) {
    const heading = page.querySelector("h1");
    header.textContent = heading?.textContent.trim() || messages.details;
    if (heading) heading.hidden = true;
    for (const link of page.querySelectorAll("a[href]")) {
      const href = link.getAttribute("href");
      if (!href.startsWith("#")) link.href = new URL(href, url).href;
    }
    for (const form of page.querySelectorAll("form")) {
      form.setAttribute("action", new URL(form.getAttribute("action") || url, url).href);
    }
    for (const script of page.querySelectorAll('script:not([type="application/json"])')) {
      script.remove();
    }
    document.title = title || pageTitle;
    body.replaceChildren(...page.childNodes);
    body.scrollTop = 0;
    close.focus();
    document.dispatchEvent(new CustomEvent("tulu:drawer-content", { detail: body }));
  }

  async function load(url, options = {}) {
    request?.abort();
    const controller = new AbortController();
    request = controller;
    show();
    if (!options.method) {
      header.textContent = messages.details;
      notice(messages.loading);
    }
    body.querySelector("[data-drawer-error]")?.remove();
    body.setAttribute("aria-busy", "true");
    try {
      const response = await fetch(url, { ...options, signal: controller.signal, cache: "no-store" });
      const target = new URL(response.url);
      if (!response.ok || target.origin !== location.origin) throw new Error("Page unavailable");
      const doc = new DOMParser().parseFromString(await response.text(), "text/html");
      if (controller.signal.aborted) return;
      const page = doc.querySelector("[data-app-page]");
      if (!page) throw new Error("Drawer content unavailable");
      if (doc.body.dataset.shellUser !== document.body.dataset.shellUser) {
        window.location.replace(target.href);
        return;
      }
      const cartCount = document.querySelector("[data-cart-count]");
      const newCount = doc.querySelector("[data-cart-count]");
      if (cartCount && newCount) cartCount.textContent = newCount.textContent;
      if (target.href !== location.href) history.replaceState(history.state, "", target.href);
      display(page, target.href, doc.title);
    } catch (error) {
      if (controller.signal.aborted) return;
      if (options.method && body.childNodes.length) {
        const message = document.createElement("p");
        message.className = "notice error";
        message.dataset.drawerError = "";
        message.setAttribute("role", "alert");
        message.textContent = messages.connectionLost;
        body.prepend(message);
        return;
      }
      header.textContent = messages.pageUnavailable;
      notice(messages.pageFailed, options.method ? location.href : url);
    } finally {
      if (request === controller) body.removeAttribute("aria-busy");
    }
  }

  function openDrawer(url, trigger) {
    if (url.origin !== location.origin) return;
    if (!drawer.open) opener = trigger;
    const depth = (drawerHistory()?.depth || 0) + 1;
    history.pushState({ tuluDrawer: { owner, depth } }, "", url.href);
    load(url.href);
  }

  document.addEventListener("click", (event) => {
    const link = event.target.closest("a[data-drawer]");
    if (!link || event.defaultPrevented || event.button !== 0 || event.metaKey || event.ctrlKey ||
        event.shiftKey || event.altKey || link.target || link.hasAttribute("download")) return;
    const url = new URL(link.href);
    if (url.origin !== location.origin) return;
    event.preventDefault();
    openDrawer(url, link);
  });

  document.addEventListener("tulu:open-drawer", (event) => {
    const target = new URL(event.detail.url, location.origin);
    openDrawer(target, event.detail.trigger);
  });

  drawer.addEventListener("submit", (event) => {
    const form = event.target;
    if (!form.matches("form[data-drawer-form]")) return;
    const target = new URL(form.getAttribute("action") || location.href, location.href);
    if (target.origin !== location.origin) return;
    event.preventDefault();
    if (body.getAttribute("aria-busy") === "true") return;
    const data = new FormData(form);
    if (event.submitter?.name) data.append(event.submitter.name, event.submitter.value);
    if (form.getAttribute("method")?.toLowerCase() === "post") {
      load(target.href, { method: "POST", body: data });
    } else {
      target.search = new URLSearchParams(data).toString();
      load(target.href);
    }
  });

  body.addEventListener("click", (event) => {
    const anchor = event.target.closest('a[href^="#"]');
    if (!anchor) return;
    const id = anchor.getAttribute("href").slice(1);
    if (!id) return;
    const target = body.querySelector(`#${CSS.escape(id)}`);
    if (target) {
      event.preventDefault();
      target.scrollIntoView({ block: "start" });
      target.tabIndex = -1;
      target.focus({ preventScroll: true });
    }
  });

  window.addEventListener("popstate", () => {
    if (drawerHistory()) load(location.href);
    else if (drawer.open) hide();
  });
  close.addEventListener("click", dismiss);
  drawer.addEventListener("cancel", (event) => {
    event.preventDefault();
    dismiss();
  });
}
