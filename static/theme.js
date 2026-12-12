(() => {
  const root = document.documentElement;
  const toggle = document.getElementById("themeToggle");
  const languageButtons = document.querySelectorAll("[data-lang-choice]");
  let theme = root.dataset.theme === "light" ? "light" : "dark";
  let appLanguage = "en";

  try {
    appLanguage = localStorage.getItem("app_lang") === "hi" ? "hi" : "en";
  } catch (_) {
    appLanguage = "en";
  }

  const applyTheme = (nextTheme, persist) => {
    theme = nextTheme;
    root.dataset.theme = theme;
    if (toggle) {
      const labels = appLanguage === "hi"
        ? { dark: "🌙 डार्क", light: "☀️ लाइट" }
        : { dark: "🌙 Dark", light: "☀️ Light" };
      toggle.textContent = theme === "dark" ? labels.dark : labels.light;
      toggle.setAttribute("aria-pressed", String(theme === "light"));
      toggle.setAttribute("aria-label", appLanguage === "hi"
        ? `वर्तमान थीम ${theme === "dark" ? "डार्क" : "लाइट"} है। थीम बदलने के लिए दबाएँ।`
        : `Current theme: ${theme}. Activate to switch theme.`);
    }
    if (persist) {
      try {
        localStorage.setItem("theme", theme);
      } catch (_) {
        // The selected theme remains active for this page when storage is unavailable.
      }
    }
  };

  applyTheme(theme, false);
  if (toggle) {
    toggle.addEventListener("click", () => {
      applyTheme(theme === "dark" ? "light" : "dark", true);
    });
  }

  const applyLanguage = (language, persist) => {
    appLanguage = language === "hi" ? "hi" : "en";
    root.lang = appLanguage;
    document.querySelectorAll("[data-en][data-hi]").forEach((element) => {
      element.textContent = element.dataset[appLanguage];
    });
    document.querySelectorAll("[data-en-placeholder][data-hi-placeholder]").forEach((element) => {
      element.placeholder = element.dataset[`${appLanguage}Placeholder`];
    });
    document.querySelectorAll("[data-en-aria-label][data-hi-aria-label]").forEach((element) => {
      element.setAttribute("aria-label", element.dataset[`${appLanguage}AriaLabel`]);
    });
    document.querySelectorAll(".password-toggle").forEach((button) => {
      const input = button.parentElement.querySelector("input");
      if (input) {
        const visible = input.type === "text";
        const subject = input.name === "password"
          ? (appLanguage === "hi" ? "पासवर्ड" : "password")
          : (appLanguage === "hi" ? "PIN" : "PIN");
        button.setAttribute(
          "aria-label",
          appLanguage === "hi"
            ? `${visible ? "छिपाएँ" : "दिखाएँ"} ${subject}`
            : `${visible ? "Hide" : "Show"} ${subject}`
        );
      }
    });
    applyTheme(theme, false);
    languageButtons.forEach((button) => {
      const selected = button.dataset.langChoice === appLanguage;
      button.setAttribute("aria-pressed", String(selected));
      button.classList.toggle("is-active", selected);
    });
    if (persist) {
      try {
        localStorage.setItem("app_lang", appLanguage);
      } catch (_) {
        // The selected language remains active for this page when storage is unavailable.
      }
    }
    window.dispatchEvent(new CustomEvent("app-language-change", {
      detail: { language: appLanguage }
    }));
  };

  languageButtons.forEach((button) => {
    button.addEventListener("click", () => {
      applyLanguage(button.dataset.langChoice, true);
    });
  });
  window.getAppLanguage = () => appLanguage;
  applyLanguage(appLanguage, false);

  let speechRequestId = 0;
  let clearPendingVoiceWait = null;

  window.cancelHealthSummary = () => {
    speechRequestId += 1;
    if (clearPendingVoiceWait) {
      clearPendingVoiceWait();
      clearPendingVoiceWait = null;
    }
    if ("speechSynthesis" in window) {
      window.speechSynthesis.cancel();
    }
  };

  window.speakHealthSummary = (text, language, handlers = {}) => {
    if (
      !("speechSynthesis" in window)
      || typeof window.speechSynthesis.getVoices !== "function"
      || typeof window.speechSynthesis.speak !== "function"
      || typeof window.SpeechSynthesisUtterance !== "function"
      || !text
    ) {
      return false;
    }

    const synthesis = window.speechSynthesis;
    const selectedLanguage = language === "hi" ? "hi" : "en";
    const requestId = speechRequestId + 1;
    window.cancelHealthSummary();
    speechRequestId = requestId;

    const getMatchingVoice = (voices) => {
      const voiceLanguage = (voice) => (voice.lang || "").toLowerCase();
      const voiceNames = selectedLanguage === "hi"
        ? ["google हिन्दी", "microsoft swara"]
        : ["google uk english female", "microsoft neerja"];
      const preferredVoice = voiceNames
        .map((name) => voices.find((voice) => (voice.name || "").toLowerCase().includes(name)))
        .find(Boolean);
      if (preferredVoice) {
        return preferredVoice;
      }

      return selectedLanguage === "hi"
        ? voices.find((voice) => voiceLanguage(voice).startsWith("hi-in"))
          || voices.find((voice) => voiceLanguage(voice).startsWith("hi"))
        : voices.find((voice) => voiceLanguage(voice).startsWith("en-in"))
          || voices.find((voice) => voiceLanguage(voice).startsWith("en-gb"))
          || voices.find((voice) => voiceLanguage(voice).startsWith("en-us"));
    };

    const speak = (voice, usingDefaultVoice) => {
      if (speechRequestId !== requestId) {
        return;
      }

      const utterance = new window.SpeechSynthesisUtterance(text);
      utterance.lang = selectedLanguage === "hi"
        ? "hi-IN"
        : (voice && /^en-(IN|GB)/i.test(voice.lang || "") ? voice.lang : "en-US");
      utterance.rate = 0.95;
      utterance.pitch = 1.0;
      if (voice) {
        utterance.voice = voice;
      }
      utterance.onstart = handlers.onstart || null;
      utterance.onend = handlers.onend || null;
      utterance.onerror = (event) => {
        if (speechRequestId !== requestId) {
          return;
        }
        if (!usingDefaultVoice && event && ["language-unavailable", "voice-unavailable", "not-supported"].includes(event.error)) {
          synthesis.cancel();
          speak(undefined, true);
          return;
        }
        if (handlers.onerror) {
          handlers.onerror(event);
        }
      };

      try {
        synthesis.speak(utterance);
      } catch (error) {
        if (!usingDefaultVoice) {
          speak(undefined, true);
        } else if (handlers.onerror) {
          handlers.onerror(error);
        }
      }
    };

    let voices = synthesis.getVoices();
    if (voices.length) {
      const voice = getMatchingVoice(voices);
      speak(voice, !voice);
      return true;
    }

    let timeoutId;
    let previousVoicesChanged = null;
    let listeningWithProperty = false;
    const onVoicesChanged = () => {
      voices = synthesis.getVoices();
      if (!voices.length) {
        return;
      }
      clearPendingVoiceWait();
      clearPendingVoiceWait = null;
      const voice = getMatchingVoice(voices);
      speak(voice, !voice);
    };
    const finishWaiting = () => {
      clearTimeout(timeoutId);
      if (typeof synthesis.removeEventListener === "function") {
        synthesis.removeEventListener("voiceschanged", onVoicesChanged);
      } else if (listeningWithProperty) {
        synthesis.onvoiceschanged = previousVoicesChanged;
      }
      if (clearPendingVoiceWait === finishWaiting) {
        clearPendingVoiceWait = null;
      }
    };
    clearPendingVoiceWait = finishWaiting;

    if (typeof synthesis.addEventListener === "function") {
      synthesis.addEventListener("voiceschanged", onVoicesChanged);
    } else {
      previousVoicesChanged = synthesis.onvoiceschanged;
      synthesis.onvoiceschanged = (event) => {
        if (typeof previousVoicesChanged === "function") {
          previousVoicesChanged.call(synthesis, event);
        }
        onVoicesChanged();
      };
      listeningWithProperty = true;
    }

    timeoutId = setTimeout(() => {
      finishWaiting();
      speak(undefined, true);
    }, 500);
    voices = synthesis.getVoices();
    if (voices.length) {
      onVoicesChanged();
    }
    return true;
  };

  document.querySelectorAll(".password-toggle").forEach((button) => {
    const input = button.parentElement.querySelector("input");
    const openEye = button.querySelector(".password-eye-open");
    const closedEye = button.querySelector(".password-eye-closed");
    if (!input) {
      return;
    }
    button.addEventListener("click", () => {
      const visible = input.type === "password";
      input.type = visible ? "text" : "password";
      button.setAttribute("aria-pressed", String(visible));
      button.setAttribute(
        "aria-label",
        `${visible ? "Hide" : "Show"} ${input.name === "password" ? "password" : "PIN"}`
      );
      if (openEye) {
        openEye.classList.toggle("hidden", visible);
      }
      if (closedEye) {
        closedEye.classList.toggle("hidden", !visible);
      }
    });
  });
})();
