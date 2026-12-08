import { messages } from "./messages.js";
import { addDraftItem } from "./pwa.js";

let queued = Promise.resolve();

document.addEventListener("submit", (event) => {
  const form = event.target;
  if (!form.matches("form[data-cart-add]")) return;
  const page = form.closest("[data-app-page], [data-drawer-body]");
  const feedback = page.querySelector("[data-cart-feedback]");
  if (!feedback) return;
  event.preventDefault();
  const menu = page.querySelector("[data-public-menu]");
  if (!navigator.onLine && menu && window.isSecureContext) {
    const { productId, productName, productPrice, productMax } = form.dataset;
    const result = addDraftItem(menu.dataset.shopId, menu.dataset.shopName, {
      id: productId, name: productName, price: productPrice, max: Number(productMax),
    });
    feedback.hidden = false;
    feedback.classList.toggle("error", result !== messages.draftSaved);
    feedback.textContent = result;
    return;
  }
  const button = event.submitter || form.querySelector("button");
  if (button.disabled) return;
  const label = button.textContent;
  button.disabled = true;
  button.textContent = messages.adding;

  async function addItem() {
    try {
      const response = await fetch(form.getAttribute("action"), {
        method: "POST",
        body: new FormData(form),
        headers: { Accept: "application/json" },
      });
      const result = await response.json();
      if (result.confirm && result.url) {
        if (typeof document.querySelector("[data-app-drawer]")?.showModal === "function") {
          document.dispatchEvent(new CustomEvent("tulu:open-drawer", {
            detail: { url: result.url, trigger: button },
          }));
        } else {
          location.assign(result.url);
        }
        return;
      }
      if (response.ok) {
        for (const count of document.querySelectorAll("[data-cart-count]")) count.textContent = result.count;
      }
      feedback.hidden = false;
      feedback.classList.toggle("error", !response.ok);
      feedback.textContent = result.message;
      if (response.ok) {
        const cart = document.querySelector(".account-nav .cart-link");
        const link = document.createElement("a");
        link.href = cart.href;
        link.dataset.drawer = "";
        link.textContent = messages.viewCart;
        feedback.append(" ", link);
      }
    } catch {
      feedback.hidden = false;
      feedback.classList.add("error");
      feedback.textContent = messages.cartFailed;
    } finally {
      button.disabled = false;
      button.textContent = label;
    }
  }

  queued = queued.then(addItem, addItem);
});
