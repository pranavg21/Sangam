"use strict";

const element = (id) => document.getElementById(id);
const rupees = new Intl.NumberFormat("en-IN", {
  style: "currency", currency: "INR", maximumFractionDigits: 0, minimumFractionDigits: 0
});

// The fixed, whole-rupee example mirrors ADV-2048 in seed_demo.py.
// The full application stores money in integer paise.
const deposits = [
  { button: element("deposit-a"), split: [25000, 0] },
  { button: element("deposit-b"), split: [2000, 15500] }
];
const lines = [{ key: "a", net: 27000 }, { key: "b", net: 15500 }];
const selected = new Set();

function render() {
  let total = 0;
  lines.forEach(({ key, net }, index) => {
    let paid = 0;
    for (const deposit of selected) paid += deposit.split[index];
    total += paid;
    element(key + "-paid").textContent = rupees.format(paid);
    element(key + "-open").textContent = rupees.format(net - paid);
  });
  for (const deposit of deposits) {
    deposit.button.setAttribute("aria-pressed", String(selected.has(deposit)));
  }
  const remaining = 42500 - total;
  element("matched").textContent = rupees.format(total);
  element("open").textContent = rupees.format(remaining);
  element("count").textContent = selected.size + " of 2";
  element("progress").value = total;
  element("reset").disabled = selected.size === 0;
  const state = remaining === 0 ? "balanced" : selected.size ? "partial" : "empty";
  document.body.dataset.state = state;
  const result = {
    balanced: ["Cash balances. One allowance gap remains.",
      "Both deposits match the net advice. Billing still needs to review the ₹2,000 difference on line 01."],
    partial: [rupees.format(remaining) + " still unmatched",
      selected.has(deposits[0])
        ? "The split deposit can cover ₹2,000 on line 01 and ₹15,500 on line 02."
        : "Line 02 is covered. TXN-2048A can match the remaining ₹25,000 on line 01."],
    empty: ["Two deposits to match",
      "The first deposit covers part of line 01. The second contributes to both lines."]
  };
  [element("result-title").textContent, element("result-text").textContent] = result[state];
}

for (const deposit of deposits) {
  deposit.button.addEventListener("click", () => {
    if (selected.has(deposit)) selected.delete(deposit);
    else selected.add(deposit);
    render();
  });
}

element("reset").addEventListener("click", () => {
  selected.clear();
  element("review").open = false;
  render();
  deposits[0].button.focus();
});
render();
