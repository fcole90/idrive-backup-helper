async ({ folderName, folderNameCandidates, settleMinMs, settleMaxMs }) => {
  const sleep = (ms) => new Promise((resolve) => setTimeout(resolve, ms));
  const randomDelay = () => settleMinMs + Math.floor(Math.random() * (settleMaxMs - settleMinMs + 1));
  const candidateNames = Array.isArray(folderNameCandidates) && folderNameCandidates.length > 0
    ? folderNameCandidates
    : [folderName];
  const scrollingEl = document.scrollingElement || document.body;
  const forceClick = (el) => {
    if (!el) {
      return;
    }

    ["mouseenter", "mouseover", "mousedown", "mouseup", "click"].forEach((eventName) => {
      el.dispatchEvent(new MouseEvent(eventName, {
        view: window,
        bubbles: true,
        cancelable: true,
        buttons: 1,
      }));
    });
  };

  const findFolderTrigger = () => {
    const rows = [...document.querySelectorAll("#file_list_container > li")];
    const targetRow = rows.find((row) => {
      const nameEl = row.querySelector("a.fldr") || row.querySelector(".file_name a") || row.querySelector(".file_name span");
      const candidateName = nameEl ? (nameEl.getAttribute("title") || nameEl.textContent.trim()) : "";
      return candidateNames.includes(candidateName);
    });

    if (!targetRow) {
      return null;
    }

    return targetRow.querySelector("a.fldr") || targetRow.querySelector(".file_name a") || targetRow;
  };

  // IDrive appends rows as the list scrolls (about 50 at a time), so a folder
  // with thousands of entries needs many scrolls, and reaching the bottom only
  // means the list is complete once no new rows arrive after a pause. A fixed
  // scroll count reached only part of a 2,989-entry folder, and stopping at the
  // first bottom gave up while IDrive was still appending.
  const rowCount = () => document.querySelectorAll("#file_list_container > li").length;
  const atBottom = () =>
    Math.ceil(scrollingEl.scrollTop + window.innerHeight) >= scrollingEl.scrollHeight - 10;
  const listEndIdleMs = 3000;
  const maxScrolls = 2000;

  let folderTrigger = findFolderTrigger();
  let scrollAttempts = 0;
  let idleSince = null;
  const listEnded = () => idleSince !== null && Date.now() - idleSince >= listEndIdleMs;
  while (!folderTrigger && scrollAttempts < maxScrolls && !listEnded()) {
    const rowsBefore = rowCount();
    window.scrollBy(0, 700 + Math.floor(Math.random() * 500));
    await sleep(randomDelay());
    folderTrigger = findFolderTrigger();
    scrollAttempts += 1;
    if (atBottom() && rowCount() === rowsBefore) {
      idleSince = idleSince ?? Date.now();
    } else {
      idleSince = null;
    }
  }

  if (!folderTrigger) {
    const loader = document.querySelector("#file_list_container #loader, #file_list_container li.loader");
    const loaderVisible = Boolean(loader && loader.getClientRects().length > 0 &&
      window.getComputedStyle(loader).display !== "none");
    return {
      ok: false,
      rowNotFound: true,
      reason: `Folder row not found after scrolling: ${candidateNames.join(" or ")} ` +
        `(${rowCount()} row(s) loaded, ${scrollAttempts} scroll(s), ` +
        `${listEnded() ? "list end reached" : "scroll limit reached"}, ` +
        `loader ${loaderVisible ? "visible" : "hidden"}, ` +
        `scroll ${Math.round(scrollingEl.scrollTop)}+${window.innerHeight} of ${scrollingEl.scrollHeight})`,
    };
  }

  // IDrive shows the folder-open failure ("There is some problem. Try later.") in
  // one of several `.error_msg` divs on the page — the shown one is NOT necessarily
  // the first in the DOM, so scan them all and match the banner text rather than
  // trusting a single querySelector (which kept landing on a permanently-hidden
  // box). Return the visible banner's text, or null when none is showing.
  const visibleErrorBannerText = () => {
    const boxes = [...document.querySelectorAll(".error_msg")];
    for (const box of boxes) {
      const style = window.getComputedStyle(box);
      const visible =
        style.display !== "none" &&
        style.visibility !== "hidden" &&
        box.getClientRects().length > 0;
      if (!visible) {
        continue;
      }
      const text = (box.textContent || "").trim();
      if (/problem|try later/i.test(text)) {
        return text;
      }
    }
    return null;
  };

  folderTrigger.scrollIntoView({ block: "center" });
  await sleep(randomDelay());
  forceClick(folderTrigger);

  // After the click IDrive either navigates into the folder or, when the backend
  // refuses to open it, flashes the error banner and stays on the current folder.
  // Poll for that banner across the normal post-click settle delay: a broken folder
  // is reported immediately instead of silently "succeeding" and pushing the caller
  // into a long retry loop, while a healthy click never shows it and pays the same
  // total delay as before.
  const pollSliceMs = 150;
  const errorDeadline = Date.now() + randomDelay();
  while (Date.now() < errorDeadline) {
    const bannerText = visibleErrorBannerText();
    if (bannerText) {
      return {
        ok: false,
        folderUnavailable: true,
        reason: `IDrive refused to open folder "${candidateNames[0]}": ${bannerText}`,
      };
    }
    await sleep(pollSliceMs);
  }

  return { ok: true };
};
