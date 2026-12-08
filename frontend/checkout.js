function connectCheckoutForms(root) {
  for (const checkout of root.querySelectorAll("[data-checkout]")) {
    if (checkout.dataset.checkoutReady) continue;
    checkout.dataset.checkoutReady = "true";
    const address = checkout.elements.namedItem("address");
    const feesData = checkout.closest("[data-app-page], [data-drawer-body]").querySelector("#checkout-delivery-fees");
    const fees = JSON.parse(feesData.textContent);
    const quantities = Array.from(checkout.querySelectorAll("[data-unit-cents]"));
    const feeLabel = checkout.querySelector("[data-delivery-fee]");
    const totalLabel = checkout.querySelector("[data-checkout-total]");
    const totalRow = checkout.querySelector("[data-total-row]");

    function showPrice() {
      const subtotal = quantities.reduce((sum, field) => {
        const value = field.valueAsNumber;
        return field.validity.valid && Number.isInteger(value) ? sum + value * Number(field.dataset.unitCents) : sum;
      }, Number(checkout.dataset.subtotalCents || 0));
      if (address) {
        const fee = fees[address.value] || 0;
        feeLabel.textContent = (fee / 100).toFixed(2);
        totalLabel.textContent = ((fee + subtotal) / 100).toFixed(2);
        totalRow.hidden = subtotal === 0;
      }
    }

    for (const button of checkout.querySelectorAll("[data-add-quantity]")) {
      const quantity = button.closest(".product-actions").querySelector("[data-unit-cents]");
      function updateButton() {
        button.disabled = (quantity.valueAsNumber || 0) >= Number(quantity.max);
      }
      button.hidden = false;
      button.addEventListener("click", () => {
        quantity.value = String(Math.min((quantity.valueAsNumber || 0) + 1, Number(quantity.max)));
        quantity.dispatchEvent(new Event("input", { bubbles: true }));
      });
      quantity.addEventListener("input", updateButton);
      updateButton();
    }
    checkout.addEventListener("input", showPrice);
    showPrice();
  }
}

connectCheckoutForms(document);
document.addEventListener("tulu:drawer-content", (event) => connectCheckoutForms(event.detail));
