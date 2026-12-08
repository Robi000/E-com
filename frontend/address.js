function connectAddressForms(root) {
  for (const form of root.querySelectorAll("[data-address-form]")) {
    if (form.dataset.addressReady) continue;
    form.dataset.addressReady = "true";
    const compound = form.elements.namedItem("compound");
    const block = form.elements.namedItem("block");
    const floor = form.elements.namedItem("floor");

    function updateFloor() {
      const floors = block.selectedOptions[0]?.dataset.floors;
      if (floors !== undefined) floor.max = floors;
      else floor.removeAttribute("max");
    }

    function showBuildings() {
      for (const option of block.options) {
        if (!option.value) continue;
        option.disabled = option.dataset.compound !== compound.value;
        option.hidden = option.disabled;
        if (option.disabled && option.selected) block.value = "";
      }
      updateFloor();
    }

    compound.addEventListener("change", showBuildings);
    block.addEventListener("change", updateFloor);
    showBuildings();
  }
}

connectAddressForms(document);
document.addEventListener("tulu:drawer-content", (event) => connectAddressForms(event.detail));
