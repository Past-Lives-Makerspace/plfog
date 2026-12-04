/* Share a calendar post to your own Instagram (#1457): the post page's Share button.
 *
 * Alpine component `plSocialShare(configId)`, on templates/social/post.html. `configId` names a
 * json_script block written by social.team_views._share_config: `caption` (the caption plus each
 * handle as an @ tag) and `files` ([{url, name, type}], in carousel order, each url the members-gated
 * social:download view, which redirects to a short-lived signed link in the private bucket).
 *
 * The share sheet only exists where the browser can share files (phones): `supported` is
 * navigator.canShare({files}) for a probe file, and the page shows a line instead elsewhere. The
 * files are fetched as soon as the page knows it can share, because Safari only lets
 * navigator.share run shortly after the tap; the tap copies the caption first (Instagram drops shared
 * text), then opens the sheet with the files.
 *
 * Loaded once, deferred, from hub/base.html's <head> before Alpine (FRONTEND.md, Scripts under hx-boost).
 */
(function () {
  "use strict";

  var FAILED = "Couldn't get the files ready to share. Use Download instead.";

  function canShareFiles() {
    if (!navigator.canShare || !window.File) return false;
    try {
      return navigator.canShare({ files: [new File([""], "probe.jpg", { type: "image/jpeg" })] });
    } catch (problem) {
      return false;
    }
  }

  function fetchFile(entry) {
    return fetch(entry.url, { credentials: "same-origin" }).then(function (response) {
      if (!response.ok) throw new Error(FAILED);
      return response.blob();
    }).then(function (blob) {
      return new File([blob], entry.name, { type: entry.type || blob.type });
    });
  }

  function copyText(text) {
    if (window.isSecureContext && navigator.clipboard) return navigator.clipboard.writeText(text).catch(function () {});
    return Promise.resolve();
  }

  function registerPlSocialShare() {
    window.Alpine.data("plSocialShare", function (configId) {
      var config = JSON.parse(document.getElementById(configId).textContent);
      var ready = null;
      return {
        supported: false,
        busy: false,
        error: "",
        copied: false,
        init() {
          this.supported = canShareFiles();
          if (this.supported) ready = Promise.all(config.files.map(fetchFile));
        },
        async share() {
          if (this.busy) return;
          this.busy = true;
          this.error = "";
          try {
            await copyText(config.caption);
            this.copied = true;
            var files = await (ready || Promise.all(config.files.map(fetchFile)));
            if (!navigator.canShare({ files: files })) throw new Error("This phone can't share these files. Use Download instead.");
            await navigator.share({ files: files });
          } catch (problem) {
            // Closing the share sheet is not a failure.
            if (!problem || problem.name !== "AbortError") {
              this.error = (problem && problem.message) || FAILED;
              ready = null;
            }
          } finally {
            this.busy = false;
          }
        },
      };
    });
  }

  if (window.Alpine) registerPlSocialShare();
  else document.addEventListener("alpine:init", registerPlSocialShare);
})();
