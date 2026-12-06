/* Edit Layout's square cropper (templates/social/_layout_form.html, Morlock 2026-12-05).
 *
 * Mounts Cropper.js on the chosen class photo, locked to a square, and writes the square to the
 * hidden [data-square-x], [data-square-y] and [data-square-size] inputs in the photo's own pixels,
 * which is what ClassRecord.set_square_photo checks and social.class_posts cuts. Cropper's preview
 * shows the square in [data-square-preview], the slide's window.
 *
 * Choosing another photo ([data-square-photo] radios) swaps the image and starts the square over:
 * centred and as large as fits. The saved square is restored only on the photo it was saved on.
 *
 * Two ways in. On Edit Layout's own page this file is a body script and boots the page as it lands.
 * In the Content Calendar's post popup, static/js/social_calendar.js loads this file the first time an
 * editor arrives and calls window.plSquareCropper.boot(popupBody) after every arrival.
 *
 * Loads Cropper.js from the same CDN as hero_cropper.js on first use. Like hero_cropper.js it never
 * reads pixels, so the photo loads as a plain img (checkCrossOrigin off): the R2 bucket sends no CORS
 * headers.
 */
(function () {
    "use strict";

    var CROPPER_CSS = "https://cdn.jsdelivr.net/npm/cropperjs@1.6.1/dist/cropper.min.css";
    var CROPPER_JS = "https://cdn.jsdelivr.net/npm/cropperjs@1.6.1/dist/cropper.min.js";

    function loadStylesheet(href) {
        if (document.querySelector('link[href="' + href + '"]')) return;
        var link = document.createElement("link");
        link.rel = "stylesheet";
        link.href = href;
        document.head.appendChild(link);
    }

    function loadScript(src) {
        return new Promise(function (resolve, reject) {
            if (window.Cropper) return resolve();
            var existing = document.querySelector('script[src="' + src + '"]');
            if (existing) {
                existing.addEventListener("load", function () { resolve(); });
                existing.addEventListener("error", reject);
                return;
            }
            var s = document.createElement("script");
            s.src = src;
            s.async = true;
            s.onload = function () { resolve(); };
            s.onerror = reject;
            document.head.appendChild(s);
        });
    }

    function boot(root) {
        var form = (root || document).querySelector("[data-square-layout]");
        if (!form) return;
        var image = form.querySelector("[data-square-image]");
        var preview = form.querySelector("[data-square-preview]");
        var xInput = form.querySelector("[data-square-x]");
        var yInput = form.querySelector("[data-square-y]");
        var sizeInput = form.querySelector("[data-square-size]");
        var radios = Array.prototype.slice.call(form.querySelectorAll("[data-square-photo]"));
        if (!image || !radios.length) return;

        // The square saved with the page belongs to the photo checked when the page loaded.
        var savedFor = (radios.find(function (r) { return r.checked; }) || radios[0]).value;
        var saved = sizeInput.value ? {
            x: parseInt(xInput.value, 10), y: parseInt(yInput.value, 10), size: parseInt(sizeInput.value, 10),
        } : null;
        var instance = null;

        function write(data) {
            // Cropper keeps the box square; round to whole pixels and keep it the smaller side.
            var side = Math.round(Math.min(data.width, data.height));
            xInput.value = Math.max(0, Math.round(data.x));
            yInput.value = Math.max(0, Math.round(data.y));
            sizeInput.value = side;
        }

        function mount(url, restore) {
            if (instance) { instance.destroy(); instance = null; }
            image.src = url;
            loadStylesheet(CROPPER_CSS);
            loadScript(CROPPER_JS).then(function () {
                var start = function () {
                    instance = new window.Cropper(image, {
                        aspectRatio: 1,
                        viewMode: 1,
                        autoCropArea: 1,
                        background: false,
                        movable: false,
                        zoomable: false,
                        scalable: false,
                        rotatable: false,
                        checkCrossOrigin: false,
                        checkOrientation: false,
                        preview: preview,
                        ready: function () {
                            if (restore) {
                                instance.setData({ x: restore.x, y: restore.y, width: restore.size, height: restore.size });
                            }
                            write(instance.getData());
                        },
                        cropend: function () { write(instance.getData()); },
                    });
                };
                if (image.complete && image.naturalWidth) start();
                else image.addEventListener("load", start, { once: true });
            });
        }

        radios.forEach(function (radio) {
            radio.addEventListener("change", function () {
                if (!radio.checked) return;
                mount(radio.getAttribute("data-url"), radio.value === savedFor ? saved : null);
            });
        });
        var checked = radios.find(function (r) { return r.checked; }) || radios[0];
        checked.checked = true;
        mount(checked.getAttribute("data-url"), checked.value === savedFor ? saved : null);
    }

    window.plSquareCropper = { boot: boot };
    // On its own page only: in the popup, social_calendar.js boots the popup once the editor is in it.
    if (!document.querySelector("[data-social-dialog] [data-square-layout]")) {
        if (document.readyState === "loading") {
            document.addEventListener("DOMContentLoaded", function () { boot(document); }, { once: true });
        } else {
            boot(document);
        }
    }
})();
