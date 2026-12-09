async ({ fileName, rowIndex, cooldownMs }) => {
  const sleep = (ms) => new Promise((resolve) => setTimeout(resolve, ms));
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

  const findTargetRow = () => {
    const rows = [...document.querySelectorAll("#file_list_container > li")];
    return rows.find((row) => {
      if (row.querySelector("a.fldr")) {
        return false;
      }

      const nameEl = row.querySelector(".file_name a") || row.querySelector(".file_name span");
      const candidateName = nameEl ? (nameEl.getAttribute("title") || nameEl.textContent.trim()) : "";
      return candidateName === fileName;
    });
  };

  let targetRow = findTargetRow();
  if (!targetRow && Number.isInteger(rowIndex)) {
    window.scrollTo(0, Math.max(0, rowIndex * 48 - Math.floor(window.innerHeight / 2)));
    await sleep(600);
    targetRow = findTargetRow();
  }

  // Rows arrive as the list scrolls; see click_folder_by_name.js. Stop only
  // when the bottom stays put with no new rows across a few pauses.
  const rowCount = () => document.querySelectorAll("#file_list_container > li").length;
  const atBottom = () =>
    Math.ceil(scrollingEl.scrollTop + window.innerHeight) >= scrollingEl.scrollHeight - 10;
  let scrollAttempts = 0;
  let idleSince = null;
  while (!targetRow && scrollAttempts < 2000 && !(idleSince !== null && Date.now() - idleSince >= 3000)) {
    const rowsBefore = rowCount();
    window.scrollBy(0, 900);
    await sleep(250);
    targetRow = findTargetRow();
    scrollAttempts += 1;
    if (atBottom() && rowCount() === rowsBefore) {
      idleSince = idleSince ?? Date.now();
    } else {
      idleSince = null;
    }
  }

  if (!targetRow) {
    // The reason leaves out the name: the caller logs it as its own field, and
    // a name inside free text is harder to anonymize.
    return { ok: false, reason: "File row not found after scrolling" };
  }

  targetRow.scrollIntoView({ block: "center" });
  await sleep(400);

  const menuTrigger =
    targetRow.querySelector(".file_menu_list a img") ||
    targetRow.querySelector(".file_menu_list a");
  if (!menuTrigger) {
    return { ok: false, reason: "File menu not found" };
  }

  forceClick(menuTrigger);
  await sleep(400);

  const downloadButton = document.querySelector("ul#content.menu_inside .file_menu_download");
  if (!downloadButton || window.getComputedStyle(downloadButton).display === "none") {
    forceClick(document.body);
    return { ok: false, reason: "Download action unavailable" };
  }

  const parentLi = downloadButton.closest("li");
  if (parentLi) {
    parentLi.classList.add("hover");
  }
  downloadButton.classList.add("hover");
  forceClick(downloadButton);
  await sleep(cooldownMs);
  forceClick(document.body);

  return { ok: true };
};
