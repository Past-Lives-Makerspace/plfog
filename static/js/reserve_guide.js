// plReserveGuide: the steps of "Reserve or Create an Event" (#1952, templates/hub/reserve_guide.html).
// Registered from hub/base.html's <head> before Alpine, on whichever side of alpine:init this lands
// (FRONTEND.md, Scripts under hx-boost).
//
// One form holds every step; a step only shows and hides, so going back keeps what was typed and
// nothing is stored before the one save on Review. The server decides everything that matters:
// this reads the rendered form, asks hub_reserve_day what is at the place picked, and refuses to
// move on while that answer is a refusal. The save checks it all again.
//
// The date and the two half hour selects are what a person sets. They write the hidden starts_at and
// ends_at the forms read, and fire change on them, which is what the repeat picker and the reminder
// toggles listen for.
(function () {
  var START = 1;
  var WHERE = 2;
  var DETAILS = 3;
  var REVIEW = 4;
  var NEXT_LABELS = { 1: 'Next: Where and When', 2: 'Next: Event Details', 3: 'Next: Review' };

  function daysBetween(from, to) {
    return Math.round((Date.parse(to + 'T00:00Z') - Date.parse(from + 'T00:00Z')) / 86400000);
  }

  function daysAfter(iso, count) {
    return new Date(Date.parse(iso + 'T00:00Z') + count * 86400000).toISOString().slice(0, 10);
  }

  function shortDay(iso) {
    var parts = iso.split('-').map(Number);
    return new Date(parts[0], parts[1] - 1, parts[2]).toLocaleDateString('en-US', {
      weekday: 'short', month: 'short', day: 'numeric',
    });
  }

  function clock(time) {
    var parts = time.split(':').map(Number);
    return (parts[0] % 12 || 12) + ':' + String(parts[1]).padStart(2, '0') + ' ' + (parts[0] < 12 ? 'AM' : 'PM');
  }

  function component() {
    return {
      phase: START,
      reached: START,
      what: '',
      errorSteps: [],
      day: '',
      start: '',
      end: '',
      endDay: '',
      endsLater: false,
      place: { name: '', url: '', area: '', own: false, somewhereElse: false, picked: false },
      scheduleLater: false,
      hasAnnounceAt: false,
      quiet: false,
      saving: false,
      proposalPublishes: false,
      reservation: null,
      heldWhileWaiting: [],
      spaceOpen: false,
      asking: false,
      rows: [],
      heading: '',

      init() {
        var config = JSON.parse(this.$root.dataset.config);
        this.what = config.what;
        this.phase = this.reached = config.phase;
        this.errorSteps = config.errorSteps;
        if (config.errorSteps.length) this.reached = this.lastStep();
        this.proposalPublishes = config.proposalPublishes;
        this.reservation = config.reservation;
        this.heldWhileWaiting = config.heldWhileWaiting;
        this.readTimes(config.startsAt, config.endsAt);
        var announce = this.field('publish_at');
        this.scheduleLater = this.hasAnnounceAt = Boolean(announce && announce.value);
        var quiet = this.field('announcement_held');
        this.quiet = Boolean(quiet && quiet.checked);
        this.$watch('what', () => this.$nextTick(() => this.whatChanged()));
        this.$nextTick(() => {
          this.readPlace();
          if (this.phase === REVIEW) this.summarize();
          if (this.place.picked && !this.$refs.day.firstElementChild) this.ask();
        });
      },

      // --- Reading the form ---

      form() { return this.$refs.form; },

      field(name) { return this.form().querySelector('[name="' + name + '"]:not(:disabled)'); },

      radioLabel(name) {
        var on = this.form().querySelector('[name="' + name + '"]:checked:not(:disabled)');
        return on ? on.closest('label').querySelector('[data-label], .pl-radio-option__label').firstChild.textContent.trim() : '';
      },

      readTimes(startsAt, endsAt) {
        this.day = startsAt.slice(0, 10);
        this.start = startsAt.slice(11, 16);
        this.end = endsAt.slice(11, 16);
        this.endDay = endsAt.slice(0, 10);
        this.endsLater = Boolean(this.endDay && this.endDay !== this.day);
      },

      placeSelect() { return { room: this.$refs.room, tool: this.$refs.tool, event: this.$refs.area }[this.what]; },

      readPlace() {
        var select = this.placeSelect();
        var option = select && select.selectedOptions[0];
        var waiting = !option || 'pick' in option.dataset;
        // Somewhere Else posts a blank Location like the placeholder does, so the browser cannot tell them apart.
        if (select && this.what === 'event') {
          select.setCustomValidity(waiting ? 'Pick a location, or Somewhere Else.' : '');
        }
        this.place = {
          picked: !waiting,
          name: waiting ? '' : option.textContent.trim(),
          url: waiting ? '' : option.dataset.url || '',
          area: waiting ? '' : this.what === 'event' ? option.value : option.dataset.area || '',
          own: !waiting && option.dataset.own === '1',
          somewhereElse: !waiting && this.what === 'event' && !option.value,
        };
      },

      // --- What changes as it is filled in ---

      whatChanged() {
        this.reached = this.phase;
        this.errorSteps = [];
        this.readPlace();
        this.syncTimes();
      },

      placeChanged() {
        this.readPlace();
        this.ask();
      },

      syncTimes() {
        var later = this.what === 'event' && this.endsLater && this.endDay;
        this.write(this.$refs.starts, this.day && this.start ? this.day + 'T' + this.start : '');
        this.write(this.$refs.ends, this.day && this.end ? (later ? this.endDay : this.day) + 'T' + this.end : '');
        var backwards = this.$refs.starts.value && this.$refs.ends.value && this.$refs.ends.value <= this.$refs.starts.value;
        this.$refs.end.setCustomValidity(backwards ? 'End time must be after the start.' : '');
        this.ask();
      },

      write(input, value) {
        if (input.value === value) return;
        input.value = value;
        input.dispatchEvent(new Event('change', { bubbles: true }));
      },

      // Review has the one box its own refusal is about: the mark goes as soon as the box is filled.
      typed() {
        var check = window.plComposerValidation;
        if (this.phase !== REVIEW || !check) return;
        if (!check.firstInvalid(this.$root.querySelector('[data-composer-step="' + REVIEW + '"]'))) this.forgive(REVIEW);
      },

      changed(event) {
        var name = event.target.name || '';
        if (name === 'publish_at') this.hasAnnounceAt = event.target.value !== '';
        if (name === 'announcement_held') this.quiet = event.target.checked;
        // A repeat can put a later date over something, so the same check hears it.
        if (name.indexOf('repeat') === 0) this.ask();
      },

      // --- What is there then ---

      // Draws the day and the clash message. Never while a save is on its way: the save has its own say.
      ask() {
        var host = this.$refs.day;
        if (this.saving) return Promise.resolve();
        if (!this.place.picked || this.what === 'tool') {
          host.replaceChildren();
          return Promise.resolve();
        }
        var asked = new URLSearchParams();
        new FormData(this.form()).forEach((value, name) => {
          var wanted = ['what', 'item', 'area', 'ends_at'].includes(name) || name.indexOf('repeat') === 0;
          if (wanted && typeof value === 'string') asked.append(name, value);
        });
        // The day shows as soon as a date is picked, before there is a start time to check.
        asked.append('starts_at', this.$refs.starts.value || this.day);
        if (this.reservation) asked.append('reservation', this.reservation);
        // A newer question replaces this one (hx-sync on the element), and its promise then rejects.
        return window.htmx
          .ajax('GET', host.dataset.url + '?' + asked.toString(), { source: host, target: host, swap: 'innerHTML' })
          .then(() => { if (!this.taken()) this.forgive(WHERE); })
          .catch(() => {});
      },

      taken() { return Boolean(this.$refs.day.querySelector('[data-room-clash="taken"]')); },

      forgive(step) { this.errorSteps = this.errorSteps.filter((n) => n !== step); },

      // --- Moving between steps ---

      hasStep(n) {
        if (n === DETAILS) return this.what !== 'room' && this.what !== 'tool';
        return n !== REVIEW || this.what !== 'tool';
      },

      lastStep() { return this.hasStep(REVIEW) ? REVIEW : WHERE; },

      after(n) { return n === WHERE && !this.hasStep(DETAILS) ? REVIEW : n + 1; },

      before(n) { return n === REVIEW && !this.hasStep(DETAILS) ? WHERE : n - 1; },

      done(n) { return n < this.reached && n !== this.phase && !this.errorSteps.includes(n); },

      // Opening its own page is the way on for a tool, and for a room that needs more than a time.
      leaves() { return this.phase === WHERE && (this.what === 'tool' || this.place.own); },

      nextLabel() {
        if (this.leaves()) return this.place.name ? 'Open ' + this.place.name : 'Open Its Page';
        return this.phase === WHERE && !this.hasStep(DETAILS) ? NEXT_LABELS[DETAILS] : NEXT_LABELS[this.phase];
      },

      show(n) {
        this.phase = n;
        this.reached = Math.max(this.reached, n);
        if (n === REVIEW) this.summarize();
        this.$nextTick(() => this.$refs.top.scrollIntoView({ block: 'nearest' }));
      },

      refuse(step, control) {
        if (!this.errorSteps.includes(step)) this.errorSteps = this.errorSteps.concat(step);
        this.phase = step;
        this.$nextTick(() => {
          if (control) window.plComposerValidation.flag(control);
          else this.$refs.day.scrollIntoView({ block: 'center' });
        });
        return false;
      },

      filledIn(step) {
        var check = window.plComposerValidation;
        var pane = this.$root.querySelector('[data-composer-step="' + step + '"]');
        // undefined for the moment a boosted arrival takes to run the body script; the server is the gate.
        var control = check ? check.firstInvalid(pane) : null;
        if (control) return this.refuse(step, control);
        this.forgive(step);
        return true;
      },

      // Whether this step may be left going forward. Event Details asks about the room again, because a repeat is set there.
      async passes(step) {
        if (!this.filledIn(step)) return false;
        if (step === START || this.what === 'tool' || this.place.own) return true;
        await this.ask();
        return this.taken() ? this.refuse(WHERE) : true;
      },

      async next() {
        if (this.asking || this.saving) return;
        this.asking = true;
        try {
          if (!(await this.passes(this.phase))) return;
          if (this.leaves()) {
            window.location.assign(this.place.url + (this.day ? '?day=' + this.day : ''));
            return;
          }
          this.show(this.after(this.phase));
        } finally {
          this.asking = false;
        }
      },

      back() { this.show(this.before(this.phase)); },

      // Make It an Event, on the Review of a reservation not saved yet: the room, time and purpose stay as they are.
      makeEvent() {
        var title = this.$root.querySelector('#id_title');
        var purpose = this.field('purpose').value.trim();
        if (purpose && !title.value.trim()) title.value = purpose;
        this.$refs.area.value = this.place.area;
        this.what = 'event';
        this.show(DETAILS);
      },

      // A step behind opens at once; one ahead is reached by passing each step before it.
      async goTo(n) {
        if (n <= this.phase) {
          this.show(n);
          return;
        }
        while (this.phase < n) {
          var from = this.phase;
          await this.next();
          if (this.phase <= from) return;
        }
      },

      // Enter in a box moves on, as Next does, rather than pressing a save nobody can see.
      entered(event) {
        if (this.phase === REVIEW || !event.target.matches('input:not([type="file"]), select')) return;
        event.preventDefault();
        this.next();
      },

      // Caught on the way down, before htmx hears it: only Review saves, and only a form with nothing missing.
      submitting(event) {
        var ready = this.phase === REVIEW && !this.saving &&
          [START, WHERE, DETAILS, REVIEW].every((n) => !this.hasStep(n) || this.filledIn(n));
        if (!ready) {
          event.preventDefault();
          event.stopPropagation();
          return;
        }
        this.saving = true;
        window.htmx.trigger(this.$refs.day, 'htmx:abort');
      },

      // --- Review ---

      when() {
        if (!this.day || !this.start || !this.end) return '';
        var later = this.what === 'event' && this.endsLater && this.endDay && this.endDay !== this.day;
        var first = this.firstDay();
        return shortDay(first) + ', ' + clock(this.start) + ' to ' +
          (later ? shortDay(daysAfter(first, daysBetween(this.day, this.endDay))) + ', ' : '') + clock(this.end);
      },

      // A series whose rule skips the date picked begins on its first date that fits; the repeat's own summary names it.
      firstDay() {
        var repeat = this.what === 'event' && this.field('repeat');
        var sentence = this.$root.querySelector('.pl-repeat__sentence');
        return (repeat && repeat.value !== 'none' && sentence && sentence.dataset.firstDate) || this.day;
      },

      announcement() {
        if (this.$root.dataset.road === 'review') return this.proposalPublishes ? 'As soon as you save' : 'Once a reviewer approves it';
        if (this.scheduleLater && this.hasAnnounceAt) {
          var at = this.field('publish_at').value;
          return shortDay(at.slice(0, 10)) + ', ' + clock(at.slice(11, 16));
        }
        return this.quiet ? 'None until someone presses Announce now' : 'As soon as you save';
      },

      reminders() {
        var names = { remind_7d: '7 days before', remind_3d: '3 days before', remind_1d: '1 day before', notify_happening_now: 'As it begins' };
        return Object.keys(names)
          .filter((name) => { var box = this.field(name); return box && box.checked; })
          .map((name) => names[name]).join(', ');
      },

      summarize() {
        var open = this.field('space_open');
        this.spaceOpen = Boolean(open && open.checked);
        var rows = [['Where', this.place.name], ['When', this.when()]];
        if (this.what === 'event') {
          var repeat = this.field('repeat');
          var sentence = this.$root.querySelector('.pl-repeat__sentence');
          var guild = this.field('guild');
          if (repeat && repeat.value !== 'none') rows.push(['Repeats', sentence ? sentence.textContent.trim() : '']);
          rows.push(['Space', open && open.checked ? 'Open to others' : 'Closed to others']);
          rows.push(['Guild', guild ? (guild.value ? guild.selectedOptions[0].textContent.trim() : '') : this.$root.dataset.guild]);
          rows.push(['Audience', this.radioLabel('google_calendar_target')]);
          rows.push(['Announcement', this.announcement()]);
          rows.push(['Reminder', this.reminders()]);
          this.heading = this.field('title') ? this.field('title').value : '';
        } else {
          rows.push(['Space', open && open.checked ? 'Open to others' : 'Closed to others']);
          this.heading = '';
        }
        this.rows = rows.filter((row) => row[1]).map((row) => ({ name: row[0], value: row[1] }));
      },

      // Whether the save releases the reservation this event was made from. A proposal that only asks for its room
      // leaves it standing until somebody approves; the server decides it again the same way.
      releasesNow() {
        return this.$root.dataset.road === 'direct' || this.proposalPublishes ||
          (!this.spaceOpen && this.heldWhileWaiting.includes(Number(this.place.area)));
      },

      saveLabel() {
        if (this.what !== 'event') return 'Reserve';
        if (this.$root.dataset.road === 'review') return this.proposalPublishes ? 'Publish Event' : 'Submit for Review';
        var verb = this.place.somewhereElse ? 'Save' : 'Reserve';
        if (this.scheduleLater && this.hasAnnounceAt) return verb + ' and Schedule';
        return verb + (this.quiet ? ' and Publish' : ' and Announce');
      },
    };
  }

  function register() { window.Alpine.data('plReserveGuide', component); }

  if (window.Alpine) register();
  else document.addEventListener('alpine:init', register);
})();
