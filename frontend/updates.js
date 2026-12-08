import { messages as copy } from "./messages.js";

const orderNotice = document.querySelector("[data-order-updates]");

if (orderNotice) {
  const storageKey = `delivertulu.order-updates.${orderNotice.dataset.user}`;
  const messages = orderNotice.querySelector("[data-update-messages]");
  let cursor = "";
  let polling = false;

  // Continue polling even if this browser blocks local storage.
  try {
    cursor = localStorage.getItem(storageKey) || "";
  } catch {}

  orderNotice.querySelector("[data-dismiss]").addEventListener("click", () => {
    orderNotice.hidden = true;
    messages.replaceChildren();
  });

  async function checkOrders() {
    if (document.hidden || polling) return;
    polling = true;
    try {
      const url = new URL(orderNotice.dataset.orderUpdates, location.origin);
      if (cursor) url.searchParams.set("after", cursor);
      const response = await fetch(url, { headers: { Accept: "application/json" }, cache: "no-store" });
      if (!response.ok) return;
      const { data } = await response.json();
      if (!data.length) return;

      const latest = data.at(-1);
      for (const detail of document.querySelectorAll("[data-current-order], [data-order-row]")) {
        const current = data.find((event) => event.code === (detail.dataset.currentOrder || detail.dataset.orderRow));
        if (!current) continue;
        const status = detail.querySelector("[data-order-status]");
        if (status.dataset.state !== "pending") continue;
        status.dataset.state = current.status;
        status.textContent = current.status_label;
        const confirm = detail.querySelector("[data-confirm-receipt]");
        if (confirm) confirm.hidden = current.status !== "on_the_way";
        const alternatives = detail.querySelector("[data-order-alternatives]");
        if (alternatives) {
          alternatives.querySelector("[data-order-reason]").textContent = current.reason;
          alternatives.hidden = !current.reason;
        }
      }
      orderNotice.hidden = false;
      for (const event of data) {
        const item = document.createElement("li");
        const link = document.createElement("a");
        link.textContent = copy.viewOrder;
        link.href = event.url;
        link.dataset.drawer = "";
        item.append(event.message, " ", link);
        messages.append(item);
      }
      cursor = String(latest.id);
      try { localStorage.setItem(storageKey, cursor); } catch {}
    } catch {
      // The next interval will retry a failed connection.
    } finally {
      polling = false;
    }
  }

  document.addEventListener("visibilitychange", checkOrders);
  checkOrders();
  setInterval(checkOrders, 12000);
}
