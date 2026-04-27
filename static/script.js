document.addEventListener("DOMContentLoaded", () => {
  const dateEl = document.getElementById("quickDate");
  const timeEl = document.getElementById("quickTime");
  const btn = document.getElementById("quickConfirmBtn");
  const msg = document.getElementById("quickMsg");

  if (!dateEl || !timeEl || !btn || !msg) return;

  const container = btn.closest(".step-media");

  function showMessage(text, isError = false) {
    msg.textContent = text;
    msg.style.color = isError ? "#ffb3b3" : "#ffffff";

    msg.classList.remove("show");
    requestAnimationFrame(() => msg.classList.add("show"));

    if (container) {
      container.classList.remove("pulse");
      void container.offsetWidth; // restart animation
      container.classList.add("pulse");
    }
  }

  btn.addEventListener("click", () => {
    const d = dateEl.value;
    const t = timeEl.value;

    if (!d || !t) {
      showMessage("Please choose a date and time.", true);
      return;
    }

    const formatted = new Date(`${d}T${t}`);
    const nice = isNaN(formatted.getTime())
      ? `${d} at ${t}`
      : `${formatted.toLocaleDateString()} at ${formatted.toLocaleTimeString([], { hour: "2-digit", minute: "2-digit" })}`;

    showMessage(`✅ Confirmed! Slot saved for ${nice}.`);
  });
});