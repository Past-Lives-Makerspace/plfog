/* Price for these times (#1856): Regular price, Sliding scale or Percent off on orientation times.
 *
 * Alpine component `plPriceTerms(kind)`, the root of templates/hub/partials/_price_terms_fields.html.
 * `kind` follows the radio (x-model), and `offered` says whether the picked orientation has a fixed
 * price above $0: its <option> carries data-priced (hub.forms.PricedTypeSelect). The picker is the
 * orientation select inside the nearest [data-price-terms-scope]. The server decides again
 * (hub.forms.clean_price_terms).
 *
 * Percent off with no number yet waits (plAutosaveHold, guild_autosave.js) and puts the cursor in
 * the box: a page that saves itself would otherwise post it at once and refuse the blank. The
 * number's own change then saves both.
 *
 * Loaded once, deferred, from hub/base.html's <head> before Alpine (FRONTEND.md, Scripts
 * under hx-boost).
 */
(function () {
  "use strict";

  function registerPlPriceTerms() {
    window.Alpine.data("plPriceTerms", function (kind) {
      return {
        kind: kind,
        offered: true,
        init: function () {
          var self = this;
          var picker = this.$root.closest("[data-price-terms-scope]").querySelector('select[name$="orientation_type"]');
          function follow() {
            var option = picker.selectedOptions[0];
            self.offered = !!option && option.hasAttribute("data-priced");
          }
          picker.addEventListener("change", follow);
          follow();
          var percent = this.$root.querySelector('input[name$="percent_off"]');
          var percentOff = this.$root.querySelector('input[type="radio"][value="percent"]');
          percentOff.plAutosaveHold = function () { return !percent.value; };
          percentOff.addEventListener("change", function () {
            if (!percent.value) self.$nextTick(function () { percent.focus(); });
          });
        },
      };
    });
  }

  if (window.Alpine) {
    registerPlPriceTerms();
  } else {
    document.addEventListener("alpine:init", registerPlPriceTerms);
  }
})();
