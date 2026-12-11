/* Submit Content on the Social Media tab (#1457): the member's caption, handles and files, sent
 * straight to the private bucket.
 *
 * Alpine component `plSocialSubmit(configId)`, on templates/social/submit.html. `configId` names a
 * json_script block written by social.views._page_config: `startUrl`, `confirmUrl` (with a 0 where
 * the file's id goes) and Instagram's caption limits (`maxCharacters`, `maxHashtags`, `maxMentions`)
 * from social/instagram_limits.py, so no limit is written here.
 *
 * The flow: read each video's length from a <video> element's metadata; post the caption, the
 * handles box and each file's name, type, size and length as JSON to startUrl, which answers with a
 * signed upload form per file (or a message, shown as is); upload each file to its form with a
 * progress bar (XHR, for upload progress); post confirmUrl for each; then show the thank-you state.
 *
 * Loaded once, deferred, from hub/base.html's <head> before Alpine (FRONTEND.md, Scripts under
 * hx-boost).
 */
(function () {
  "use strict";

  // Some browsers leave the type blank for an iPhone photo or a MOV; the extension decides then.
  var TYPES_BY_EXTENSION = { heic: "image/heic", heif: "image/heif", mov: "video/quicktime", mp4: "video/mp4" };
  var GENERIC_ERROR = "Something went wrong sending your content. Check your connection and press Submit again.";
  // fetch() rejects with the browser's own wording when a request never completes: "Load failed" in
  // Safari, "Failed to fetch" in Chrome. A member saw "Load failed" with no hint it was the Wi-Fi (#1575).
  var OFFLINE_ERROR = "Your content didn't send because the connection dropped. Check your Wi-Fi or data and press Submit again.";
  // A video whose metadata never loads is sent with no length, and the server says it could not read it.
  var METADATA_TIMEOUT_MS = 15000;
  // Hashtags and @ tags counted as social/instagram_limits.py counts them.
  var HASHTAG = /(^|[^\p{L}\p{N}_#])#[\p{L}\p{N}_]+/gu;
  var MENTION = /(^|[^\p{L}\p{N}_@])@[A-Za-z0-9._]+/gu;

  function contentType(file) {
    if (file.type) return file.type;
    var extension = (file.name.split(".").pop() || "").toLowerCase();
    return TYPES_BY_EXTENSION[extension] || "";
  }

  function sizeLabel(bytes) {
    if (bytes >= 1000000) return (bytes / 1000000).toFixed(1) + " MB";
    return Math.max(1, Math.round(bytes / 1000)) + " KB";
  }

  function count(pattern, text) {
    return (text.match(pattern) || []).length;
  }

  // Instagram cuts a caption at about this many characters behind "more" in the feed.
  var CAPTION_PREVIEW_CHARACTERS = 125;

  // No numeric entities: linked() runs HASHTAG over the escaped text, and "&#39;" reads as the
  // hashtag #39, whose span broke the entity ("Saturday&#39;s" in the preview). Named ones carry no #.
  function escapeHtml(text) {
    return text.replace(/[&<>"']/g, function (c) {
      return { "&": "&amp;", "<": "&lt;", ">": "&gt;", '"': "&quot;", "'": "&apos;" }[c];
    });
  }

  // The caption as Instagram shows it: escaped first, then #tags and @tags in its link colour.
  function linked(text) {
    return escapeHtml(text)
      .replace(HASHTAG, function (match, before) { return before + '<span class="pl-ig__link">' + match.slice(before.length) + "</span>"; })
      .replace(MENTION, function (match, before) { return before + '<span class="pl-ig__link">' + match.slice(before.length) + "</span>"; });
  }

  function handlesIn(box) {
    return box.split(/[\s,]+/).map(function (word) { return word.replace(/^@+/, ""); }).filter(Boolean);
  }

  function videoSeconds(file) {
    return new Promise(function (resolve) {
      var video = document.createElement("video");
      var url = URL.createObjectURL(file);
      var timer = setTimeout(function () { done(null); }, METADATA_TIMEOUT_MS);
      function done(seconds) {
        clearTimeout(timer);
        URL.revokeObjectURL(url);
        resolve(seconds);
      }
      video.preload = "metadata";
      video.muted = true;
      video.onloadedmetadata = function () { done(isFinite(video.duration) ? video.duration : null); };
      video.onerror = function () { done(null); };
      video.src = url;
    });
  }

  function csrfToken() {
    var meta = document.querySelector('meta[name="csrf-token"]');
    return meta ? meta.getAttribute("content") || "" : "";
  }

  function postJson(url, body) {
    return fetch(url, {
      method: "POST",
      credentials: "same-origin",
      headers: { "Content-Type": "application/json", "X-CSRFToken": csrfToken() },
      body: JSON.stringify(body),
    }).catch(function () {
      throw new Error(OFFLINE_ERROR);
    }).then(function (response) {
      return response.json().catch(function () { return {}; }).then(function (data) {
        if (!response.ok) throw new Error(data.error || GENERIC_ERROR);
        return data;
      });
    });
  }

  function uploadTo(form, entry) {
    return new Promise(function (resolve, reject) {
      // A signed PUT of the file itself (#1575): R2 has no presigned POST. The signature fixes the
      // size and the Content-Type, so the headers sent must be exactly the ones the server signed.
      var xhr = new XMLHttpRequest();
      xhr.open(form.method, form.url);
      Object.keys(form.headers).forEach(function (name) { xhr.setRequestHeader(name, form.headers[name]); });
      xhr.upload.onprogress = function (event) {
        if (event.lengthComputable) entry.progress = Math.round((event.loaded / event.total) * 100);
      };
      xhr.onload = function () {
        if (xhr.status >= 200 && xhr.status < 300) resolve();
        else reject(new Error("'" + entry.name + "' didn't upload. Press Submit to try again."));
      };
      xhr.onerror = function () { reject(new Error("'" + entry.name + "' didn't upload. Check your connection and press Submit again.")); };
      xhr.send(entry.file);
    });
  }

  function registerPlSocialSubmit() {
    window.Alpine.data("plSocialSubmit", function (configId) {
      var config = JSON.parse(document.getElementById(configId).textContent);
      var nextId = 0;
      return {
        caption: "",
        handles: "",
        files: [],
        phase: "form",
        error: "",
        dragging: false,
        slide: 0,
        dragFrom: null,
        dragOver: null,
        captionOpen: false,
        max: { characters: config.maxCharacters, hashtags: config.maxHashtags, mentions: config.maxMentions },
        get characters() {
          return Array.from(this.caption).length;
        },
        get hashtags() {
          return count(HASHTAG, this.caption);
        },
        get mentions() {
          return count(MENTION, this.caption) + handlesIn(this.handles).length;
        },
        get tagged() {
          return handlesIn(this.handles);
        },
        get captionCut() {
          return !this.captionOpen && Array.from(this.caption).length > CAPTION_PREVIEW_CHARACTERS;
        },
        get captionHtml() {
          var text = this.captionCut ? Array.from(this.caption).slice(0, CAPTION_PREVIEW_CHARACTERS).join("") + "…" : this.caption;
          return linked(text);
        },
        // Carousel order: drag a tile onto another, or use its arrows. The preview shows the moved file.
        move(from, to) {
          if (from === null || to === null || from === to || to < 0 || to >= this.files.length) return;
          var moved = this.files.splice(from, 1)[0];
          this.files.splice(to, 0, moved);
          this.slide = to;
        },
        dragStart(index, event) {
          this.dragFrom = index;
          event.dataTransfer.effectAllowed = "move";
          event.dataTransfer.setData("text/plain", String(index));
        },
        dragEnd() {
          this.dragFrom = null;
          this.dragOver = null;
        },
        dropOn(index) {
          this.move(this.dragFrom, index);
          this.dragEnd();
        },
        go(step) {
          var last = this.files.length - 1;
          this.slide = Math.min(last, Math.max(0, this.slide + step));
        },
        add(fileList) {
          Array.from(fileList || []).forEach(function (file) {
            nextId += 1;
            var kind = contentType(file).indexOf("video/") === 0 ? "video" : "photo";
            this.files.push({
              id: nextId, file: file, name: file.name, sizeLabel: sizeLabel(file.size), progress: 0, state: "Waiting",
              kind: kind, url: URL.createObjectURL(file), unviewable: false,
            });
          }, this);
          this.error = "";
        },
        drop(event) {
          this.dragging = false;
          if (this.phase !== "sending") this.add(event.dataTransfer.files);
        },
        remove(index) {
          URL.revokeObjectURL(this.files[index].url);
          this.files.splice(index, 1);
          this.slide = Math.min(this.slide, Math.max(0, this.files.length - 1));
        },
        reset() {
          this.files.forEach(function (entry) { URL.revokeObjectURL(entry.url); });
          this.slide = 0;
          this.captionOpen = false;
          this.caption = "";
          this.handles = "";
          this.files = [];
          this.error = "";
          this.phase = "form";
        },
        async submit() {
          if (this.phase === "sending") return;
          this.error = "";
          this.phase = "sending";
          this.files.forEach(function (entry) { entry.progress = 0; entry.state = "Waiting"; });
          try {
            var described = [];
            for (var i = 0; i < this.files.length; i += 1) {
              var file = this.files[i].file;
              var type = contentType(file);
              var duration = type.indexOf("video/") === 0 ? await videoSeconds(file) : null;
              described.push({ name: file.name, type: type, size: file.size, duration: duration });
            }
            var started = await postJson(config.startUrl, { caption: this.caption, instagram_handles: this.handles, chosen_files: described });
            for (var n = 0; n < started.uploads.length; n += 1) {
              var entry = this.files[n];
              var form = started.uploads[n];
              entry.state = "Uploading";
              await uploadTo(form, entry);
              await postJson(config.confirmUrl.replace("/0/", "/" + form.asset + "/"), {});
              entry.progress = 100;
              entry.state = "Done";
            }
            this.phase = "done";
          } catch (problem) {
            this.error = problem.message || GENERIC_ERROR;
            this.phase = "form";
          }
        },
      };
    });
  }

  if (window.Alpine) registerPlSocialSubmit();
  else document.addEventListener("alpine:init", registerPlSocialSubmit);
})();
