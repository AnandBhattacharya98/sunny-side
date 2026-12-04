/* Playful pipeline board (feature switch "fun_board"). Loaded after static/motion/app-motion.js.
   - Taps on Sunny's journey stops jump to that column (handy on phones, where columns scroll sideways)
   - Hot matches (score 9+) get a flame, empty columns get a friendly line
   - Moving a card forward gets a small burst in the column's colour and a cheer from Sunny
   Everything checks "reduce motion", and nothing here can stop a move from saving. */
(function () {
  'use strict';
  var mq = window.matchMedia ? window.matchMedia('(prefers-reduced-motion: reduce)') : null;
  function calm() { return !!(mq && mq.matches); }
  function $all(sel, root) { return Array.prototype.slice.call((root || document).querySelectorAll(sel)); }

  var EMPTY = {
    whatsapp: ['📎', 'Paste a job link above to add it', 'or drop a card here'],
    new: ['📬', 'Inbox zero! New matches land here', 'or drop a card here'],
    shortlisted: ['⭐', 'Star the jobs you like best', 'drop a card here'],
    applied: ['🚀', 'Your first application will blast off here', 'drop a card here'],
    interviewing: ['🎤', 'Interviews show up here. Sunny’s warming up!', 'drop a card here'],
    offer: ['🎁', 'Your offer will land right here', 'drop a card here'],
    rejected: ['☀️', 'Nothing here. Keep shining!', 'drop a card here']
  };
  var COLOURS = {
    shortlisted: ['#FFA700', '#FFC04D', '#FFE08A'],
    applied: ['#8B5CF6', '#C4B5FD', '#FFA700'],
    interviewing: ['#FF6B3D', '#FDBA74', '#FFA700'],
    new: ['#3B82F6', '#93C5FD', '#FFA700']
  };
  var CHEERS = {
    shortlisted: 'Ooh, good pick! ⭐',
    applied: 'Application launched! 🚀 Fingers crossed.',
    interviewing: 'Interview time! You’ve got this 🎤',
    offer: 'AN OFFER!! 🎉 I’m so proud of you.',
    rejected: 'Their loss. On to the next one ☀️'
  };

  function decorate() {
    var board = document.querySelector('.board.fb-on');
    if (!board) return;
    $all('.jcard', board).forEach(function (card) {
      if (parseFloat(card.getAttribute('data-score')) >= 9) card.classList.add('fb-hot');
    });
    $all('.col', board).forEach(function (col) {
      var key = (col.id || '').replace('col-', '');
      var hint = col.querySelector('.drop-hint');
      var e = EMPTY[key];
      if (!hint || !e || hint.classList.contains('fb-empty')) return;
      hint.classList.add('fb-empty');
      hint.innerHTML = '';
      [['fb-empty-e', e[0], true], ['fb-empty-t', e[1]], ['fb-empty-s', e[2]]].forEach(function (p) {
        var s = document.createElement('span');
        s.className = p[0];
        s.textContent = p[1];
        if (p[2]) s.setAttribute('aria-hidden', 'true');
        hint.appendChild(s);
      });
    });
  }

  function jumpTo(key) {
    var col = document.getElementById('col-' + key);
    if (!col) return;
    col.scrollIntoView({ behavior: calm() ? 'auto' : 'smooth', block: 'nearest', inline: 'start' });
    col.classList.remove('fb-flash'); void col.offsetWidth; col.classList.add('fb-flash');
    setTimeout(function () { col.classList.remove('fb-flash'); }, 1100);
  }

  function hookStops() {
    $all('.fb-stop-btn').forEach(function (btn) {
      btn.addEventListener('click', function () { jumpTo(btn.getAttribute('data-col')); });
    });
  }

  function burst(card, status) {
    var A = window.SunnyAnim;
    var colours = COLOURS[status];
    if (!A || !A.confetti || !colours || calm() || !card) return;  // offers already get the big confetti
    var r = card.getBoundingClientRect();
    // A column that is scrolled out of view bursts from its stop on Sunny's strip instead
    if (r.right < 0 || r.left > innerWidth || r.bottom < 0 || r.top > innerHeight) {
      var stop = document.querySelector('.fb-stop-btn[data-col="' + status + '"]');
      if (stop) r = stop.getBoundingClientRect();
    }
    A.confetti({
      particleCount: status === 'interviewing' ? 60 : 36, spread: 60, startVelocity: 26, gravity: 1.1, ticks: 140,
      scalar: 0.8, colors: colours, shapes: status === 'shortlisted' ? ['star'] : ['circle', 'square'],
      origin: { x: (r.left + r.width / 2) / innerWidth, y: (r.top + 20) / innerHeight },
      disableForReducedMotion: true, zIndex: 30000
    });
  }

  function sunnySays(status) {
    var face = document.querySelector('.fb-sunny');
    var bubble = document.getElementById('fb-bubble');
    if (bubble && CHEERS[status]) bubble.textContent = CHEERS[status];
    if (!face) return;
    if (status === 'rejected' || status === 'archived') { face.setAttribute('data-mood', 'smile'); return; }
    face.classList.remove('fb-cheer-now'); void face.offsetWidth; face.classList.add('fb-cheer-now');
  }

  var lastMove = null;
  function hookMoves() {
    if (typeof window.moveJob === 'function' && !window.moveJob.fbWrapped) {
      var move = window.moveJob;
      window.moveJob = function (jobId, col) {
        lastMove = { jobId: jobId, col: col };
        return move.apply(this, arguments);
      };
      window.moveJob.fbWrapped = true;
    }
    if (typeof window.sunnyReactToMove === 'function' && !window.sunnyReactToMove.fbWrapped) {
      var react = window.sunnyReactToMove;
      window.sunnyReactToMove = function (status) {
        var mv = lastMove; lastMove = null;
        var out = react.apply(this, arguments);  // the card flies to its column first (app-motion.js)
        try {
          if (status === 'ready') status = 'new';
          sunnySays(status);
          if (mv) {
            var sel = '.jcard[data-job-id="' + (window.CSS && CSS.escape ? CSS.escape(mv.jobId) : mv.jobId) + '"]';
            burst(document.querySelector(sel), status);
          }
        } catch (e) { /* a celebration must never get in the way of the move */ }
        return out;
      };
      window.sunnyReactToMove.fbWrapped = true;
    }
  }

  function init() {
    decorate();
    hookStops();
    hookMoves();
  }
  // app-motion.js wraps moveJob on DOMContentLoaded too; this file is loaded after it, so it wraps on top
  if (document.readyState === 'loading') document.addEventListener('DOMContentLoaded', init);
  else init();
})();
