import { messages } from "./messages.js";

const offline = document.documentElement.hasAttribute("data-offline-mode");
const draftKey = "deliverTULU.cart-draft.v1";
const notice = document.querySelector("[data-live-offline]");
const draftNotice = document.querySelector("[data-live-draft]");
const panel = document.querySelector("[data-draft-panel]");
const reviewLink = document.querySelector("[data-draft-review]");

function readDraft() {
  try {
    const draft = JSON.parse(localStorage.getItem(draftKey));
    if (draft?.id && Array.isArray(draft.items) && draft.items.length) return draft;
  } catch {}
  return null;
}

function showConnection() {
  if (notice) notice.hidden = navigator.onLine;
  if (draftNotice) draftNotice.hidden = !navigator.onLine || !readDraft();
  if (reviewLink) reviewLink.hidden = !navigator.onLine;
}

function offlineFeedback(message) {
  const feedback = document.querySelector("[data-draft-feedback]");
  if (!feedback) return;
  feedback.textContent = message;
  feedback.hidden = false;
}

function writeDraft(draft, render = true) {
  try {
    if (draft?.items.length) localStorage.setItem(draftKey, JSON.stringify(draft));
    else localStorage.removeItem(draftKey);
  } catch {
    offlineFeedback(messages.draftStorageError);
    return false;
  }
  if (render) showDraft();
  return true;
}

export function addDraftItem(shop, name, product) {
  const draft = readDraft() || { id: crypto.randomUUID(), shop, name, items: [] };
  if (String(draft.shop) !== shop) return messages.draftOtherShop;
  const item = draft.items.find((line) => String(line.id) === product.id);
  if ((item?.quantity || 0) >= product.max) return messages.draftLimit;
  if (!item && draft.items.length >= 100) return messages.draftFull;
  if (item) Object.assign(item, product, { quantity: item.quantity + 1 });
  else draft.items.push({ ...product, quantity: 1 });
  return writeDraft(draft) ? messages.draftSaved : messages.draftStorageError;
}

function showDraft() {
  const draft = readDraft();
  showConnection();
  const review = document.querySelector("[data-draft-import]");
  if (review) {
    review.hidden = !draft;
    document.querySelector("[data-draft-empty]").hidden = Boolean(draft);
    if (draft) {
      review.elements.namedItem("draft").value = JSON.stringify(draft);
      review.querySelector("[data-draft-shop]").textContent = draft.name;
      review.querySelector("[data-draft-items]").replaceChildren(...draft.items.map((item) => {
        const line = document.createElement("li");
        line.textContent = `${item.quantity} × ${item.name}`;
        return line;
      }));
    }
  }
  if (!panel) return;
  panel.hidden = !draft;
  if (!draft) return;
  panel.querySelector("[data-draft-shop]").textContent = draft.name;
  const row = document.querySelector("[data-draft-line]");
  panel.querySelector("[data-draft-items]").replaceChildren(...draft.items.map((item) => {
    const fragment = row.content.cloneNode(true);
    fragment.querySelector("[data-draft-name]").textContent = item.name;
    const quantity = fragment.querySelector("input");
    quantity.value = item.quantity;
    quantity.max = item.max;
    quantity.addEventListener("change", () => {
      if (!quantity.validity.valid) {
        quantity.value = item.quantity;
        return;
      }
      const previous = item.quantity;
      item.quantity = quantity.valueAsNumber;
      if (!writeDraft(draft, false)) quantity.value = previous;
    });
    fragment.querySelector("button").addEventListener("click", () => {
      draft.items = draft.items.filter((line) => line.id !== item.id);
      writeDraft(draft);
    });
    return fragment;
  }));
}

if (offline) {
  panel?.querySelector("[data-draft-clear]").addEventListener("click", () => writeDraft(null));
  const menu = document.querySelector("#public-menu-data");
  if (menu) {
    const { shop, name, items } = JSON.parse(menu.textContent);
    for (const button of document.querySelectorAll("[data-draft-add]")) {
      const product = items.find((item) => String(item.id) === button.dataset.draftAdd);
      if (!product) continue;
      button.hidden = false;
      button.addEventListener("click", () => offlineFeedback(addDraftItem(String(shop), name, { ...product, id: String(product.id) })));
    }
  }
  const savedMenus = document.querySelector("[data-saved-menus]");
  if (savedMenus && "caches" in window) {
    (async () => {
      const cache = await caches.open("tulu-public-menus-v1");
      for (const key of (await cache.keys()).reverse()) {
        const response = await cache.match(key);
        const doc = new DOMParser().parseFromString(await response.text(), "text/html");
        const data = doc.querySelector("#public-menu-data");
        if (!data) continue;
        const item = document.createElement("li");
        const link = document.createElement("a");
        link.href = key.url;
        link.textContent = JSON.parse(data.textContent).name;
        item.append(link);
        const time = doc.querySelector("time");
        if (time) item.append(" · ", time);
        savedMenus.append(item);
      }
      if (savedMenus.children.length) {
        savedMenus.hidden = false;
        document.querySelector("[data-no-saved-menus]").hidden = true;
      }
    })().catch(() => {});
  }
}

function observePage(root) {
  const draft = readDraft();
  if (draft && root.querySelector("[data-imported-draft]")?.dataset.importedDraft === draft.id) {
    writeDraft(null);
  }
  showDraft();
}

observePage(document);
window.addEventListener("online", showConnection);
window.addEventListener("offline", showConnection);
window.addEventListener("storage", (event) => {
  if (event.key === draftKey) showDraft();
});
document.addEventListener("tulu:drawer-content", (event) => observePage(event.detail));

if (!offline && "serviceWorker" in navigator && window.isSecureContext) {
  const registration = navigator.serviceWorker.register("/serviceworker.js").then(() => navigator.serviceWorker.ready);
  registration.then(({ active }) => {
    active.postMessage({ type: "language", language: document.documentElement.lang });
  }).catch(() => {});
  function savePublicMenu(root) {
    const menu = root.querySelector("[data-public-menu]");
    if (menu) registration.then(({ active }) => active.postMessage({ type: "save-public-menu", url: menu.dataset.publicMenu })).catch(() => {});
  }
  savePublicMenu(document);
  document.addEventListener("tulu:drawer-content", (event) => savePublicMenu(event.detail));
}

const install = document.querySelector("[data-install-app]");
if (install) {
  let prompt;
  window.addEventListener("beforeinstallprompt", (event) => {
    event.preventDefault();
    prompt = event;
    install.hidden = false;
  });
  install.addEventListener("click", async () => {
    const request = prompt;
    if (!request) return;
    prompt = null;
    install.hidden = true;
    try { await request.prompt(); } catch {}
  });
  window.addEventListener("appinstalled", () => { install.hidden = true; });
  const ios = /iPad|iPhone|iPod/.test(navigator.userAgent) || (navigator.platform === "MacIntel" && navigator.maxTouchPoints > 1);
  document.querySelector("[data-ios-install]").hidden = !ios || navigator.standalone || matchMedia("(display-mode: standalone)").matches;
}
