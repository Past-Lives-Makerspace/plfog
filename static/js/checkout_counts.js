/* How far people get in the class sign-up form (#1937, classes/checkout_visits.py).
 *
 * Tells the server the first time a visitor uses each part of the form ([data-checkout-part]), and
 * why the browser refused when Next is pressed on an empty or mistyped box. The form's submit event
 * never fires then, so the press is read from the button and the reasons from the fields' own invalid
 * events. A Next that goes through is counted by the server, which gets the form itself.
 *
 * Only the part and the reason are sent, never what was typed. Reports go one at a time, because the
 * first one may be what gives the visitor a session for the next to be counted on. A failed report is
 * dropped: it never holds up the form.
 *
 * Loaded from the page body, so it runs again on every boosted arrival: the listeners are bound once
 * (a flag on window) and look the form up each time, and each arrival reports its own opening.
 */
(function () {
    function countedForm() {
        return document.querySelector("form[data-checkout-count]");
    }

    function report(part, reasons) {
        var form = countedForm();
        if (!form) return;
        var body = new URLSearchParams();
        body.append("part", part);
        reasons.forEach(function (reason) { body.append("reason", reason); });
        var url = form.getAttribute("data-checkout-count");
        var token = form.querySelector("[name=csrfmiddlewaretoken]").value;
        window.plCheckoutReports = (window.plCheckoutReports || Promise.resolve()).then(function () {
            return fetch(url, {
                method: "POST",
                body: body,
                headers: { "X-CSRFToken": token },
                credentials: "same-origin",
                keepalive: true
            });
        }).catch(function () {});
    }

    // Once per part for each arrival; the server keeps it to once per visitor.
    function reach(part) {
        var form = countedForm();
        if (!form) return;
        form.plPartsReported = form.plPartsReported || {};
        if (form.plPartsReported[part]) return;
        form.plPartsReported[part] = true;
        report(part, []);
    }

    function reasonFor(name) {
        var reasons = JSON.parse(document.getElementById("pl-checkout-reasons").textContent);
        var match = reasons.find(function (pair) { return name.indexOf(pair[0]) === 0; });
        return match ? match[1] : "other";
    }

    if (!window.plCheckoutCountsBound) {
        window.plCheckoutCountsBound = true;

        var used = function (event) {
            var part = event.target.closest && event.target.closest("[data-checkout-part]");
            if (part) reach(part.getAttribute("data-checkout-part"));
        };
        document.addEventListener("input", used);
        document.addEventListener("change", used);

        var refused = null; // the reasons gathered while a press of Next is being checked
        document.addEventListener("click", function (event) {
            var button = event.target.closest && event.target.closest("button");
            if (!button) return;
            if (button.type !== "submit") {
                used(event);
                return;
            }
            if (!button.form || button.form !== countedForm()) return;
            var press = refused = [];
            // The browser checks the boxes straight after the click, before any timer.
            setTimeout(function () {
                if (press.length) report("next", press);
                if (refused === press) refused = null;
            }, 0);
        }, true);
        document.addEventListener("invalid", function (event) {
            if (!refused || event.target.form !== countedForm()) return;
            var reason = reasonFor(event.target.name);
            if (refused.indexOf(reason) === -1) refused.push(reason);
        }, true);
    }

    reach("opened");
})();
