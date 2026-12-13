/* Shared initializer for every Quill rich-text mount (RichTextEditorWidget +
   PageContentEditorWidget). Loaded once by _components/rich_editor_assets.html.

   Why a shared, delegated init instead of per-widget inline scripts: formset rows added
   client-side (a "+ Add" button cloning a <template>'s innerHTML) never execute embedded
   <script> tags (FRONTEND.md rule 16), so a per-widget script leaves freshly-added rows
   dead. window.plRteInitAll() is idempotent (each mount is claimed once, see readyOnce)
   and is run on DOMContentLoaded, after every htmx settle, and by row-clone handlers.

   Boot contract. This file is loaded from <body>, so htmx re-runs the whole IIFE in a
   fresh scope on every boosted arrival. Anything bound to document therefore has to be
   flagged somewhere that outlives that re-execution — window, where this file already
   keeps plRteInitAll — or it stacks one more listener per visit. Issue #383.

   Seeding: by default the mount is filled from the hidden textarea's value (the email
   editors — stored values are already HTML). A mount with data-rte-seed="server" was
   pre-rendered server-side (the dual-mode page-content editors, where the stored value
   may be Markdown) and is used as-is. Either way the textarea is immediately re-seeded
   with Quill's normalized HTML so an unedited submit still carries clean markup, then
   kept in sync on every edit. */
(function () {
    "use strict";

    var TOOLBARS = {
        // The email editors' seven controls — unchanged.
        default: [
            ["bold", "italic", "underline"],
            [{ header: 2 }, { header: 3 }],
            [{ list: "bullet" }, { list: "ordered" }],
            ["link"],
            ["clean"]
        ],
        // The /help/edit/ page-content editors: + strike and blockquote. No image button
        // on purpose — help screenshots come from the committed /static/help/ pipeline.
        page: [
            ["bold", "italic", "underline", "strike"],
            [{ header: 2 }, { header: 3 }],
            [{ list: "bullet" }, { list: "ordered" }],
            ["link", "blockquote"],
            ["clean"]
        ],
        // The member wiki: the page set plus an image button. A member writing about a
        // machine has a photo, and a photo of the right blade beats three paragraphs.
        // Then the Confluence-style blocks: a panel picker (Info, Tip, Warning, Danger), a
        // checklist, a settings block (Quill's code block) and a divider.
        wiki: [
            ["bold", "italic", "underline", "strike"],
            [{ header: 2 }, { header: 3 }],
            [{ list: "bullet" }, { list: "ordered" }, { list: "check" }],
            [{ panel: [false, "info", "tip", "warning", "danger"] }],
            ["link", "blockquote", "code-block", "divider", "image"],
            ["clean"]
        ],
        // A Home announcement (#889): bold, italic and links, and nothing else.
        inline: [
            ["bold", "italic"],
            ["link"],
            ["clean"]
        ]
    };

    /* The formats an editor accepts. The inline toolbar's sanitizer keeps less than Quill's
       defaults, so a paste there is cut down to those three, and the editor never shows a
       heading or list the save would drop.

       Every other editor accepts every format Quill has registered (images, inline code and
       the wiki's panels included, which a help or wiki page's server seed can carry) except
       the four that paint text: color, background, font and size. No toolbar offers them, and
       text pasted from Google Docs carries style="color: rgb(0, 0, 0)" on every span, which
       showed black on the dark theme's background until the save's sanitizer stripped it
       (#1674, feedback request #71). A paste, the seed on open and a draft Restore all load
       HTML through Quill's clipboard, which drops any format the editor does not accept. */
    var FORMATS = {
        inline: ["bold", "italic", "link", "softbreak"]
    };
    var TEXT_PAINT = ["color", "background", "font", "size"];

    /* Read at mount time rather than once, so the wiki's panel and divider and the soft break
       (registered below, before any editor is built) are in the list. */
    function readableFormats() {
        return Object.keys(window.Quill.imports)
            .filter(function (path) {
                return /^formats\/[a-z-]+$/.test(path);
            })
            .map(function (path) {
                return path.slice("formats/".length);
            })
            .filter(function (name) {
                return TEXT_PAINT.indexOf(name) === -1;
            });
    }

    /* The wiki's block formats, registered before any editor is built.

       A panel is a block-scope class format, the same mechanism as Quill's own ql-align: the
       line keeps its tag and gains class="pl-panel-<kind>", which is the one shape the wiki
       sanitizer lets through (membership/markdown.py). Consecutive panel lines of one kind
       read as a single box through CSS. A real multi-paragraph container is not something
       Quill 2.0.3 can round-trip, which is why it is a class and not a wrapper.

       The divider is an <hr> embed. Both are registered globally, but only the wiki toolbar
       offers them, and every other editor's sanitizer drops the markup anyway. This file
       re-runs on every boosted arrival, so the registrations pass overwrite=true. */
    function registerWikiFormats() {
        if (!window.Quill) return;
        var Parchment = window.Quill.import("parchment");
        var Panel = new Parchment.ClassAttributor("panel", "pl-panel", {
            scope: Parchment.Scope.BLOCK,
            whitelist: ["info", "tip", "warning", "danger"]
        });
        var BlockEmbed = window.Quill.import("blots/block/embed");
        class Divider extends BlockEmbed {}
        Divider.blotName = "divider";
        Divider.tagName = "HR";
        window.Quill.register({ "formats/panel": Panel, "formats/divider": Divider }, true);
        var icons = window.Quill.import("ui/icons");
        icons.divider = '<svg viewBox="0 0 18 18"><line class="ql-stroke" x1="2" x2="16" y1="9" y2="9"></line></svg>';
    }

    /* A panel goes on a plain line or a heading, the only blocks the wiki sanitizer lets a
       panel class stay on. Quill would happily draw one on a list item, a quote or a code
       line, and the save would then drop it without a word, so the picker says so instead. */
    function panelHandler(quill) {
        return function (value) {
            // Each selected line, not getFormat(): a selection across a plain line and a list
            // item reports no shared list format, and the panel would still land on both.
            var range = quill.getSelection(true);
            // getLines() returns nothing for a bare cursor, so that case asks for its one line.
            var lines = range.length ? quill.getLines(range.index, range.length) : [quill.getLine(range.index)[0]];
            var blocked = value && lines.some(function (line) {
                var formats = line.formats();
                return formats.list || formats.blockquote || formats["code-block"];
            });
            if (blocked) {
                window.dispatchEvent(new CustomEvent("show-toast", {
                    detail: { message: "Panels go on plain lines. Take this line out of its list, quote or code box first.", type: "info" }
                }));
                // The picker already shows the refused kind; put it back to what the line has.
                quill.getModule("toolbar").update(range);
                return;
            }
            quill.format("panel", value, "user");
        };
    }

    function dividerHandler(quill) {
        return function () {
            // A block embed splits the line it lands in, so no newline bookkeeping here.
            // ES class syntax above, not a prototype chain: Quill 2's blots are ES classes.
            var range = quill.getSelection(true);
            quill.insertEmbed(range.index, "divider", true, "user");
            quill.setSelection(range.index + 1, 0, "silent");
        };
    }

    /* Custom toolbar handlers, keyed by the same data-rte-toolbar name.

       Quill accepts either a bare format array or a { container, handlers } object for
       modules.toolbar, and this file used to pass the bare array — which has nowhere to
       attach a handler. Moving the array into `container` is what makes the wiki image
       button possible; the two existing toolbars behave exactly as before.

       The wiki image handler uploads through the page's own endpoint and inserts the URL it
       gets back. Quill's default is a base64 data URI, which the wiki sanitizer refuses, so
       the image would silently vanish on the next render if this were left to the default. */
    function wikiImageHandler(quill, uploadUrl) {
        return function () {
            if (!uploadUrl) {
                window.dispatchEvent(new CustomEvent("show-toast", {
                    detail: { message: "Save the page first, then add photos.", type: "info" }
                }));
                return;
            }
            var input = document.createElement("input");
            input.type = "file";
            input.accept = "image/*";
            input.onchange = function () {
                var file = input.files && input.files[0];
                if (!file) return;
                var data = new FormData();
                data.append("image", file);
                var token = document.querySelector("[name=csrfmiddlewaretoken]");
                fetch(uploadUrl, {
                    method: "POST",
                    body: data,
                    headers: token ? { "X-CSRFToken": token.value } : {}
                }).then(function (response) {
                    return response.json();
                }).then(function (payload) {
                    if (payload.error) {
                        window.dispatchEvent(new CustomEvent("show-toast", {
                            detail: { message: payload.error, type: "error" }
                        }));
                        return;
                    }
                    var range = quill.getSelection(true);
                    quill.insertEmbed(range.index, "image", payload.url, "user");
                    quill.setSelection(range.index + 1, 0);
                }).catch(function () {
                    window.dispatchEvent(new CustomEvent("show-toast", {
                        detail: { message: "That photo did not upload. Try again.", type: "error" }
                    }));
                });
            };
            input.click();
        };
    }

    /* Claim a mount for one Quill instance. False when this mount was already wired, which
       is what makes plRteInitAll safe to call from four places on the same markup.

       The key is a property on the element, deliberately NOT a data- attribute. It used to
       be mount.dataset.rteReady, and that is markup: htmx serializes the body's innerHTML
       into its history snapshot, so on Back every restored mount arrived already claimed,
       plRteInitAll no-opped, and the editor came back looking perfect and completely dead
       — everything typed into the restored contenteditable was dropped on save, with no
       error anywhere. A property lives on the element object rather than in its markup, so
       it never serializes and dies with the node it belongs to. Same trap, same fix, as
       space_map_editor.js (issue #382). */
    function readyOnce(element, key) {
        if (element[key]) return false;
        element[key] = true;
        return true;
    }


    /* Shift+Enter: a new line inside the same paragraph (#1348), as in Google Docs and Word.

       Quill 2.0.3 has no soft break. Its own Break blot is only the placeholder of an empty line
       and removes itself the moment the line gains text, and its clipboard turns every <br> into
       a paragraph. So the soft break is its own inline embed, a <br class="pl-softbreak">. The
       class is what keeps it apart from Quill's Break: a blot registered with a className is
       looked up by that class, so a bare <br> the browser creates still becomes Quill's Break.
       Every sanitizer drops the class and keeps the <br>, which is what each channel already
       reads as one line break (core/html_sanitize.py rich_html_to_lines).

       A <br> that ends a block draws no line, so Shift+Enter at the end of a line puts in two,
       the cursor between them: the second only holds the empty line open until something is
       typed. sync() leaves that helper out of what is saved. */
    function registerSoftBreak() {
        if (!window.Quill) return;
        var Parchment = window.Quill.import("parchment");
        class SoftBreak extends Parchment.EmbedBlot {
            static value() {
                return true;
            }
            length() {
                return 1;
            }
        }
        SoftBreak.blotName = "softbreak";
        SoftBreak.tagName = "BR";
        SoftBreak.className = "pl-softbreak";
        window.Quill.register({ "formats/softbreak": SoftBreak }, true);
    }

    function softBreakBinding() {
        return {
            key: "Enter",
            shiftKey: true,
            handler: function (range, context) {
                // A settings (code) block keeps Quill's own Enter, a new line of code.
                if (context.format["code-block"]) return true;
                var quill = this.quill;
                if (range.length) quill.deleteText(range.index, range.length, "user");
                var line = quill.getLine(range.index);
                var atLineEnd = range.index === quill.getIndex(line[0]) + line[0].length() - 1;
                quill.insertEmbed(range.index, "softbreak", true, "user");
                if (atLineEnd) quill.insertEmbed(range.index + 1, "softbreak", true, "user");
                quill.setSelection(range.index + 1, 0, "silent");
                return false;
            }
        };
    }

    var INLINE_TAGS = /^(?:A|B|BR|CODE|EM|I|S|SPAN|STRIKE|STRONG|SUB|SUP|U)$/;

    function isInlineContent(node) {
        if (!node) return false;
        if (node.nodeType === Node.TEXT_NODE) return /\S/.test(node.textContent);
        return node.nodeType === Node.ELEMENT_NODE && INLINE_TAGS.test(node.tagName);
    }

    function besideContent(node, step) {
        var sibling = node[step];
        // Whitespace between tags is formatting, not content.
        while (sibling && sibling.nodeType === Node.TEXT_NODE && !/\S/.test(sibling.textContent)) sibling = sibling[step];
        return isInlineContent(sibling);
    }

    /* Loading HTML back in (the seed on every open, a draft Restore, a paste): a <br> with text
       or inline markup beside it is a soft break. A <br> alone in its block is Quill's empty line,
       and one between blocks (Google Docs puts those in a paste) is neither, so both keep Quill's
       own handling. */
    function softBreakMatcher(node, delta) {
        if (!besideContent(node, "previousSibling") && !besideContent(node, "nextSibling")) return delta;
        var Delta = window.Quill.import("delta");
        return new Delta().insert({ softbreak: true });
    }

    /* The HTML to save: the editor's, less the end of line helper. A block whose last child is a
       soft break, with something before it, ends in a <br> that draws nothing. */
    function savedHtml(root) {
        if (!root.querySelector("br.pl-softbreak")) return root.innerHTML;
        var copy = root.cloneNode(true);
        copy.querySelectorAll("br.pl-softbreak").forEach(function (br) {
            if (!br.nextSibling && br.previousSibling && /^(?:P|LI|H2|H3|BLOCKQUOTE)$/.test(br.parentNode.tagName)) br.remove();
        });
        return copy.innerHTML;
    }

    registerWikiFormats();
    registerSoftBreak();

    window.plRteInitAll = function () {
        if (!window.Quill) return;
        document.querySelectorAll(".pl-rte[data-rte-for]").forEach(function (mount) {
            var ta = document.getElementById(mount.dataset.rteFor);
            if (!ta) return;
            if (!readyOnce(mount, "plRteReady")) return;
            if (mount.dataset.rteSeed !== "server") {
                mount.innerHTML = ta.value;
            }
            var options = {
                theme: "snow",
                modules: {
                    toolbar: { container: TOOLBARS[mount.dataset.rteToolbar] || TOOLBARS.default },
                    keyboard: { bindings: { "soft break": softBreakBinding() } },
                    clipboard: { matchers: [["BR", softBreakMatcher]] }
                }
            };
            options.formats = FORMATS[mount.dataset.rteToolbar] || readableFormats();
            var quill = new Quill(mount, options);
            if (mount.dataset.rteToolbar === "wiki") {
                var toolbarModule = quill.getModule("toolbar");
                toolbarModule.addHandler("image", wikiImageHandler(quill, mount.dataset.rteUploadUrl || ""));
                toolbarModule.addHandler("divider", dividerHandler(quill));
                toolbarModule.addHandler("panel", panelHandler(quill));
            }
            mount.plQuill = quill;
            sync(ta, quill);
            quill.on("text-change", function (delta, oldDelta, source) {
                sync(ta, quill, source === "user");
            });
        });
    };

    /* Write Quill's HTML to the textarea and tell the page. The textarea is display:none, so
       nothing else sees a keystroke land in it: the composer's draft copy listens for input on
       the form, and the description count wants the editor's TEXT, not its HTML, so the event
       carries it (static/js/composer_description_count.js). */
    function sync(ta, quill, userEdit) {
        ta.value = savedHtml(quill.root);
        ta.dispatchEvent(new CustomEvent("pl-rte-change", { bubbles: true, detail: { text: quill.getText() } }));
        /* A member's edit also fires a plain bubbling input on the textarea, so a page that saves
           as it is edited (the guild settings autosave) hears the editor like any other field. Not
           on the seed or a programmatic write: those are not changes to save. The wiki and meeting
           editors listen on their own inputs, so they never hear it; the class composer's draft
           copy (composer_draft.js) and validity reconcile (composer_validation.js) listen for
           input on the document, so a Quill edit there now schedules both, as a keystroke in any
           other field already does (debounced, and harmless). */
        if (userEdit) ta.dispatchEvent(new Event("input", { bubbles: true }));
    }

    /* The reverse direction: something wrote the textarea behind the editor (the composer's
       draft Restore puts a kept value back and fires change on the control) and Quill has to
       show it, or the page would post one thing and display another. Bound once per document,
       for the same reason as the settle listener below. */
    if (!window.plRteChangeBound) {
        window.plRteChangeBound = true;
        document.addEventListener("change", function (event) {
            var ta = event.target;
            if (!ta || !ta.classList || !ta.classList.contains("pl-rte-source") || !ta.id) return;
            var mount = document.querySelector('.pl-rte[data-rte-for="' + ta.id + '"]');
            var quill = mount && mount.plQuill;
            if (!quill || savedHtml(quill.root) === ta.value) return;
            quill.setContents(quill.clipboard.convert({ html: ta.value }), "silent");
            sync(ta, quill);
        });
    }

    if (document.readyState === "loading") {
        document.addEventListener("DOMContentLoaded", window.plRteInitAll);
    } else {
        window.plRteInitAll();
    }
    /* hx-boost swaps the body without firing DOMContentLoaded — re-init after a settle.
       document survives that swap, so this registration has to happen exactly once per
       document or every boosted arrival at one of the six pages carrying this file leaves
       another listener behind and plRteInitAll then runs once per accumulated listener on
       every settle for the rest of the visit.

       The flag is on window because the guard has to outlive a re-execution of this file:
       a `var bound = false` in this IIFE's scope is rebuilt as false on every arrival and
       would guard nothing while looking correct on a single visit.

       The listener is a wrapper rather than window.plRteInitAll itself, so that the one
       binding always calls whichever definition is current. Each re-execution replaces
       window.plRteInitAll with a new closure, and a direct reference would pin the very
       first one for the life of the document. */
    if (!window.plRteSettleBound) {
        window.plRteSettleBound = true;
        document.addEventListener("htmx:afterSettle", function () {
            window.plRteInitAll();
        });
    }
})();
