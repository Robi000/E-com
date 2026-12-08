import { messages } from "./messages.js";

const inbox = document.querySelector("[data-vendor-inbox]");

if (inbox) {
  const announcement = document.querySelector("[data-inbox-announcement]");
  const soundButton = document.querySelector("[data-inbox-sound]");
  let newest = Number(inbox.querySelector("[data-inbox-snapshot]").dataset.latest);
  let audio;
  let polling = false;

  soundButton.addEventListener("click", async () => {
    if (audio) {
      await audio.close();
      audio = undefined;
      soundButton.textContent = messages.enableSound;
      soundButton.setAttribute("aria-pressed", "false");
      return;
    }
    if (!window.AudioContext) return;
    audio = new AudioContext();
    await audio.resume();
    soundButton.textContent = messages.disableSound;
    soundButton.setAttribute("aria-pressed", "true");
  });

  function playAlert() {
    if (!audio || audio.state !== "running") return;
    const tone = audio.createOscillator();
    const volume = audio.createGain();
    const now = audio.currentTime;
    tone.frequency.setValueAtTime(640, now);
    tone.frequency.setValueAtTime(820, now + 0.14);
    volume.gain.setValueAtTime(0.11, now);
    volume.gain.exponentialRampToValueAtTime(0.001, now + 0.32);
    tone.connect(volume).connect(audio.destination);
    tone.start(now);
    tone.stop(now + 0.32);
  }

  function revision(snapshot) {
    const rows = Array.from(snapshot.querySelectorAll("[data-order-revision]"));
    return [snapshot.dataset.pending, ...rows.map((row) => row.dataset.orderRevision)].join("|");
  }

  async function refreshInbox() {
    if (polling || (document.hidden && !audio)) return;
    polling = true;
    try {
      const url = new URL(inbox.dataset.vendorInbox, location.origin);
      const page = new URLSearchParams(location.search).get("page");
      if (page) url.searchParams.set("page", page);
      const response = await fetch(url, { cache: "no-store" });
      if (response.redirected) {
        announcement.textContent = messages.inboxRelogin;
        return;
      }
      if (!response.ok) return;
      const fragment = document.createElement("template");
      fragment.innerHTML = await response.text();
      const next = fragment.content.querySelector("[data-inbox-snapshot]");
      if (!next) return;
      const latest = Number(next.dataset.latest);
      if (latest > newest) {
        newest = latest;
        announcement.textContent = "";
        requestAnimationFrame(() => { announcement.textContent = messages.inboxNew; });
        playAlert();
      }
      const current = inbox.querySelector("[data-inbox-snapshot]");
      if (revision(current) !== revision(next) && !inbox.contains(document.activeElement)) {
        inbox.replaceChildren(next);
      }
    } catch {
      // Keep the last visible inbox when the connection drops.
    } finally {
      polling = false;
    }
  }

  document.addEventListener("visibilitychange", refreshInbox);
  setInterval(refreshInbox, 6000);
}
