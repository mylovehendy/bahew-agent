/* Bahew Agent — Landing Page Interactive Controls (Vanilla JS, zero dependencies) */
(() => {
  "use strict";

  const i18n = window.BahewI18n;
  const t = (key) => (i18n ? i18n.t(key) : key);

  const copyText = async (text) => {
    if (navigator.clipboard && window.isSecureContext) {
      try {
        await navigator.clipboard.writeText(text);
        return true;
      } catch {
        // Fallback below when clipboard permission is unavailable
      }
    }
    const ta = document.createElement("textarea");
    ta.value = text;
    ta.style.position = "fixed";
    ta.style.left = "-9999px";
    document.body.appendChild(ta);
    ta.select();
    let ok = false;
    try {
      ok = document.execCommand("copy");
    } catch {
      ok = false;
    }
    ta.remove();
    return ok;
  };

  /* 1. Sticky navbar elevation + mobile drawer */
  const floatingNav = document.querySelector(".floating-nav");
  if (floatingNav) {
    const onScroll = () => {
      floatingNav.classList.toggle("scrolled", window.scrollY > 24);
    };
    window.addEventListener("scroll", onScroll, { passive: true });
    onScroll();
  }

  const menuBtn = document.getElementById("navMenuBtn");
  const mobileDrawer = document.getElementById("mobileDrawer");
  if (menuBtn && mobileDrawer) {
    menuBtn.addEventListener("click", () => {
      const open = mobileDrawer.classList.toggle("open");
      menuBtn.setAttribute("aria-expanded", String(open));
    });
    mobileDrawer.querySelectorAll("a").forEach((link) => {
      link.addEventListener("click", () => {
        mobileDrawer.classList.remove("open");
        menuBtn.setAttribute("aria-expanded", "false");
      });
    });
  }

  /* 2. Copyable AI integration prompt pill */
  const copyAiPromptBtn = document.getElementById("copyAiPromptBtn");
  const copyAiPromptLabel = document.getElementById("copyAiPromptLabel");
  let resetPromptTimer = null;
  if (copyAiPromptBtn && copyAiPromptLabel) {
    copyAiPromptBtn.addEventListener("click", async () => {
      const promptText =
        copyAiPromptBtn.dataset.prompt ||
        t("hero.promptCopy") ||
        document.getElementById("aiPromptText")?.textContent?.trim() ||
        t("hero.promptText");
      await copyText(promptText);
      copyAiPromptLabel.textContent = t("hero.copyPromptCopied");
      if (resetPromptTimer) clearTimeout(resetPromptTimer);
      resetPromptTimer = setTimeout(() => {
        copyAiPromptLabel.textContent = t("hero.copyPromptIdle");
      }, 1800);
    });
  }

  /* 3. Generic accessible tab switcher */
  const bindTabs = ({ tabSelector, panelSelector, attr }) => {
    const tabs = [...document.querySelectorAll(tabSelector)];
    const panels = [...document.querySelectorAll(panelSelector)];
    if (!tabs.length || !panels.length) return () => {};

    const activate = (id) => {
      tabs.forEach((t) => {
        const isOn = t.getAttribute(attr) === id;
        t.classList.toggle("active", isOn);
        t.setAttribute("aria-selected", String(isOn));
      });
      panels.forEach((p) => {
        const isOn = p.getAttribute(attr) === id;
        p.classList.toggle("active", isOn);
      });
    };

    tabs.forEach((tab) => {
      tab.addEventListener("click", () => {
        const id = tab.getAttribute(attr);
        if (id) activate(id);
      });
    });

    return activate;
  };

  /* 4. Hero Animated Flow Canvas Choreography */
  const flowCanvas = document.getElementById("heroFlowCanvas");
  if (flowCanvas) {
    const inputs = [...flowCanvas.querySelectorAll(".flow-input-pill")];
    const outputs = [...flowCanvas.querySelectorAll(".flow-output-wrap")];
    const curves = [...flowCanvas.querySelectorAll(".flow-curve, .flow-beam")];
    const hub = document.getElementById("flowHub");
    const seqBadge = document.getElementById("flowSeqBadge");
    const reduceMotion = window.matchMedia && window.matchMedia("(prefers-reduced-motion: reduce)").matches;

    let activeLane = 0;
    let cycleTimer = null;
    let seqStep = 2;
    const getSeqLabels = () => {
      const labels = t("hero.seqLabels");
      return Array.isArray(labels) && labels.length ? labels : ["seq #12 streaming", "seq #14 replaying", "seq #15 resumed"];
    };
    const refreshSeqBadge = () => {
      if (!seqBadge) return;
      const labels = getSeqLabels();
      seqBadge.textContent = labels[seqStep % labels.length];
    };

    const applyLane = (lane, pulse = true) => {
      activeLane = lane;
      inputs.forEach((el) => el.classList.toggle("is-active", Number(el.dataset.flow) === lane));
      outputs.forEach((el) => el.classList.toggle("is-active", Number(el.dataset.flow) === lane));
      curves.forEach((el) => el.classList.toggle("is-active", Number(el.dataset.flow) === lane));
      if (hub && pulse && !reduceMotion) {
        hub.classList.remove("is-pulsing");
        void hub.offsetWidth;
        hub.classList.add("is-pulsing");
      }
      if (seqBadge && lane === 0 && !reduceMotion) {
        const labels = getSeqLabels();
        seqStep = (seqStep + 1) % labels.length;
        seqBadge.textContent = labels[seqStep];
      }
    };

    window.addEventListener("bahew:langchange", refreshSeqBadge);

    const stopCycle = () => {
      if (cycleTimer) {
        clearInterval(cycleTimer);
        cycleTimer = null;
      }
    };

    const startCycle = () => {
      if (reduceMotion) return;
      stopCycle();
      cycleTimer = setInterval(() => applyLane((activeLane + 1) % 3, true), 2800);
    };

    [...inputs, ...outputs].forEach((node) => {
      const lane = Number(node.dataset.flow);
      node.addEventListener("mouseenter", () => {
        stopCycle();
        applyLane(lane, true);
      });
      node.addEventListener("click", () => {
        stopCycle();
        applyLane(lane, true);
      });
      node.addEventListener("mouseleave", startCycle);
    });

    applyLane(0, false);
    startCycle();
  }

  /* 5. Section 2: Supademo 5-Card Visual Expanding Deck */
  const deckCards = [...document.querySelectorAll(".deck-card")];
  const deckDots = [...document.querySelectorAll(".deck-dot")];
  if (deckCards.length) {
    const setDeckActive = (idx) => {
      deckCards.forEach((card, i) => {
        const active = i === idx;
        card.classList.toggle("active", active);
        card.setAttribute("aria-expanded", String(active));
      });
      deckDots.forEach((dot, i) => {
        dot.classList.toggle("active", i === idx);
      });
    };

    deckCards.forEach((card, idx) => {
      card.addEventListener("click", (e) => {
        if (card.classList.contains("active") && e.target.closest("a, button")) return;
        setDeckActive(idx);
      });
      card.addEventListener("keydown", (e) => {
        if (e.key === "Enter" || e.key === " ") {
          e.preventDefault();
          setDeckActive(idx);
        } else if (e.key === "ArrowRight") {
          e.preventDefault();
          const next = (idx + 1) % deckCards.length;
          setDeckActive(next);
          deckCards[next].focus();
        } else if (e.key === "ArrowLeft") {
          e.preventDefault();
          const prev = (idx - 1 + deckCards.length) % deckCards.length;
          setDeckActive(prev);
          deckCards[prev].focus();
        }
      });
    });

    deckDots.forEach((dot, idx) => {
      dot.addEventListener("click", () => setDeckActive(idx));
    });
  }

  /* 6. Section 3: Real Admin UI Showcase Tabs */
  const consoleTabs = [...document.querySelectorAll(".console-tab")];
  const consoleImgs = [...document.querySelectorAll(".console-frame-img")];
  const consoleCaption = document.getElementById("consoleCaptionText");
  const consoleRoute = document.getElementById("consoleRouteBadge");
  const syncConsoleCaption = () => {
    const activeTab = consoleTabs.find((t) => t.classList.contains("active")) || consoleTabs[0];
    if (consoleCaption && activeTab?.dataset.caption) {
      consoleCaption.textContent = activeTab.dataset.caption;
    }
    if (consoleRoute && activeTab?.dataset.route) {
      consoleRoute.textContent = activeTab.dataset.route;
    }
  };
  if (consoleTabs.length && consoleImgs.length) {
    consoleTabs.forEach((tab) => {
      tab.addEventListener("click", () => {
        const target = tab.getAttribute("data-console");
        consoleTabs.forEach((t) => {
          const on = t === tab;
          t.classList.toggle("active", on);
          t.setAttribute("aria-selected", String(on));
        });
        consoleImgs.forEach((img) => {
          img.classList.toggle("active", img.getAttribute("data-console") === target);
        });
        syncConsoleCaption();
      });
    });
    window.addEventListener("bahew:langchange", syncConsoleCaption);
  }

  /* 7. Section 4 Bento Card 1: Interactive Data Sovereignty Toggle Rows */
  const sovRows = [...document.querySelectorAll(".sov-toggle-row")];
  const sovFactPill = document.getElementById("sovFactPill");
  const syncSovFact = () => {
    const activeRow = sovRows.find((r) => r.classList.contains("active")) || sovRows[0];
    if (sovFactPill && activeRow?.dataset.fact) {
      sovFactPill.textContent = activeRow.dataset.fact;
    }
  };
  if (sovRows.length && sovFactPill) {
    sovRows.forEach((row) => {
      row.addEventListener("click", () => {
        sovRows.forEach((r) => {
          r.classList.toggle("active", r === row);
          r.setAttribute("aria-pressed", String(r === row));
        });
        syncSovFact();
      });
    });
    window.addEventListener("bahew:langchange", syncSovFact);
  }

  /* 8. Section 4 Bento Card 2: Interactive 7-Entity Guided Hotspot Tour */
  const tourNodes = [...document.querySelectorAll(".tour-node")];
  const tourStepLabel = document.getElementById("tourStepLabel");
  const tourTitle = document.getElementById("tourTitle");
  const tourDesc = document.getElementById("tourDesc");
  const tourNextBtn = document.getElementById("tourNextBtn");
  if (tourNodes.length && tourStepLabel && tourTitle && tourDesc) {
    let tourIdx = 0;
    const setTour = (idx) => {
      tourIdx = (idx + tourNodes.length) % tourNodes.length;
      const node = tourNodes[tourIdx];
      tourNodes.forEach((n, i) => n.classList.toggle("active", i === tourIdx));
      tourStepLabel.textContent = `${tourIdx + 1} / ${tourNodes.length}`;
      tourTitle.textContent = node.dataset.title || "";
      tourDesc.textContent = node.dataset.desc || "";
    };
    tourNodes.forEach((node, i) => {
      node.addEventListener("click", () => setTour(i));
    });
    if (tourNextBtn) {
      tourNextBtn.addEventListener("click", () => setTour(tourIdx + 1));
    }
    window.addEventListener("bahew:langchange", () => setTour(tourIdx));
    setTour(0);
  }

  /* 9. Section 4 Bento Card 3: SDK Code Tabs + Copy */
  bindTabs({
    tabSelector: ".sdk-tab",
    panelSelector: ".sdk-code-panel",
    attr: "data-sdk",
  });

  const sdkCopyBtn = document.getElementById("sdkCopyBtn");
  let sdkTimer = null;
  if (sdkCopyBtn) {
    sdkCopyBtn.addEventListener("click", async () => {
      const activeCode = document.querySelector(".sdk-code-panel.active");
      if (!activeCode) return;
      await copyText(activeCode.textContent || "");
      sdkCopyBtn.textContent = t("sdk.copied");
      if (sdkTimer) clearTimeout(sdkTimer);
      sdkTimer = setTimeout(() => {
        sdkCopyBtn.textContent = t("sdk.copy");
      }, 1800);
    });
  }

  /* 10. Section 6: Comparison Camp Tabs */
  bindTabs({
    tabSelector: ".comp-tab",
    panelSelector: ".comp-panel",
    attr: "data-comp",
  });

  /* 11. i18n Init & Language Switcher Controls */
  window.addEventListener("bahew:langchange", () => {
    if (resetPromptTimer) {
      clearTimeout(resetPromptTimer);
      resetPromptTimer = null;
    }
    if (copyAiPromptLabel) {
      copyAiPromptLabel.textContent = t("hero.copyPromptIdle");
    }
    if (sdkTimer) {
      clearTimeout(sdkTimer);
      sdkTimer = null;
    }
    if (sdkCopyBtn) {
      sdkCopyBtn.textContent = t("sdk.copy");
    }
  });

  if (i18n) {
    i18n.applyLanguage(i18n.resolveLanguage());

    document.querySelectorAll("[data-lang-choice]").forEach((btn) => {
      btn.addEventListener("click", () => {
        const choice = btn.getAttribute("data-lang-choice");
        if (choice) {
          i18n.applyLanguage(choice, { persist: true, syncUrl: true });
        }
      });
    });

    document.querySelectorAll("[data-lang-toggle]").forEach((btn) => {
      btn.addEventListener("click", () => {
        const next = i18n.getLang() === "en" ? "zh" : "en";
        i18n.applyLanguage(next, { persist: true, syncUrl: true });
      });
    });
  }
})();
