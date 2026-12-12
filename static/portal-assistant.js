(() => {
  const drawer = document.getElementById("portalAssistantDrawer");
  const toggle = document.getElementById("portalAssistantToggle");
  const closeButton = document.getElementById("portalAssistantClose");
  const form = document.getElementById("portalAssistantForm");
  const input = document.getElementById("portalAssistantQuestion");
  const messagesElement = document.getElementById("portalAssistantMessages");
  const loading = document.getElementById("portalAssistantLoading");
  if (!drawer || !toggle || !closeButton || !form || !input || !messagesElement || !loading) return;

  const messages = [];
  let requestController = null;
  let requestVersion = 0;
  let isLoading = false;

  function language() {
    try {
      return localStorage.getItem("app_lang") === "hi" ? "hi" : "en";
    } catch (_) {
      return "en";
    }
  }

  function syncLanguage() {
    const lang = language();
    input.placeholder = input.getAttribute(`data-${lang}-placeholder`) || "";
    loading.textContent = lang === "hi" ? "निजी उत्तर तैयार हो रहा है…" : "Preparing a private answer…";
  }

  function appendMessage(role, content) {
    const message = { role, content };
    messages.push(message);
    const bubble = document.createElement("p");
    bubble.className = role === "user"
      ? "ml-auto max-w-[90%] whitespace-pre-wrap break-words rounded-xl bg-emerald-700 px-3 py-2 text-xs text-white"
      : "portal-assistant-bubble mr-auto max-w-[95%] whitespace-pre-wrap break-words rounded-xl px-3 py-2 text-xs";
    bubble.textContent = content;
    messagesElement.appendChild(bubble);
    messagesElement.scrollTop = messagesElement.scrollHeight;
  }

  function resetConversation() {
    requestVersion += 1;
    if (requestController) requestController.abort();
    requestController = null;
    isLoading = false;
    messages.length = 0;
    messagesElement.replaceChildren();
    input.value = "";
    loading.classList.add("hidden");
    const submitButton = form.querySelector('button[type="submit"]');
    if (submitButton) submitButton.disabled = false;
  }

  function setOpen(open) {
    drawer.classList.toggle("hidden", !open);
    toggle.setAttribute("aria-expanded", String(open));
    if (open) input.focus();
  }

  async function sendQuestion(question) {
    const text = String(question || "").trim();
    if (!text || text.length > 500 || isLoading) return;
    appendMessage("user", text);
    input.value = "";
    isLoading = true;
    const currentVersion = requestVersion;
    requestController = new AbortController();
    loading.classList.remove("hidden");
    const submitButton = form.querySelector('button[type="submit"]');
    if (submitButton) submitButton.disabled = true;

    try {
      const response = await fetch("/api/assistant", {
        method: "POST",
        credentials: "same-origin",
        headers: { "Content-Type": "application/json" },
        body: JSON.stringify({ question: text, lang: language() }),
        signal: requestController.signal
      });
      let payload;
      try {
        payload = await response.json();
      } catch (_) {
        throw new Error(language() === "hi" ? "उत्तर प्राप्त नहीं हो सका।" : "Could not retrieve an answer.");
      }
      if (response.status === 401) {
        throw new Error(language() === "hi" ? "कृपया पहले साइन इन करें।" : "Please sign in first.");
      }
      if (!response.ok || !payload || typeof payload !== "object" || typeof payload.answer !== "string") {
        const serverMessage = payload && typeof payload.error === "string" ? payload.error : "";
        throw new Error(serverMessage || (language() === "hi" ? "उत्तर उपलब्ध नहीं है।" : "The answer is unavailable."));
      }
      if (currentVersion === requestVersion) appendMessage("assistant", payload.answer);
    } catch (error) {
      if (error.name !== "AbortError" && currentVersion === requestVersion) {
        appendMessage(
          "assistant",
          error.message || (language() === "hi" ? "उत्तर प्राप्त नहीं हो सका।" : "Could not retrieve an answer.")
        );
      }
    } finally {
      if (currentVersion === requestVersion) {
        isLoading = false;
        requestController = null;
        loading.classList.add("hidden");
        if (submitButton) submitButton.disabled = false;
      }
    }
  }

  toggle.addEventListener("click", () => setOpen(drawer.classList.contains("hidden")));
  closeButton.addEventListener("click", () => setOpen(false));
  form.addEventListener("submit", (event) => {
    event.preventDefault();
    sendQuestion(input.value);
  });
  input.addEventListener("keydown", (event) => {
    if (event.key === "Enter" && !event.shiftKey) {
      event.preventDefault();
      form.requestSubmit();
    }
  });
  document.querySelectorAll(".portal-assistant-chip").forEach((chip) => {
    chip.addEventListener("click", () => {
      const question = chip.getAttribute(`data-${language()}-question`) || chip.textContent;
      sendQuestion(question);
    });
  });
  document.querySelectorAll("#patientLogoutForm, #doctorLogoutForm, #closeDoctorVisitForm").forEach((exitForm) => {
    exitForm.addEventListener("submit", resetConversation);
  });
  window.addEventListener("app-language-change", syncLanguage);
  window.addEventListener("storage", (event) => {
    if (event.key === "app_lang") syncLanguage();
  });
  document.addEventListener("keydown", (event) => {
    if (event.key === "Escape" && !drawer.classList.contains("hidden")) setOpen(false);
  });
  syncLanguage();
})();
