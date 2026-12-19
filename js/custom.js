
(function ($) {
  'use strict';

  /* ---------- Preloader ---------- */
  // Hide on DOM ready, not window load: 'load' waits for every image and
  // third-party asset, so one slow file kept whole pages blank.
  $(function () {
    $('#preloader').fadeOut('fast');
    $('body').css({ overflow: 'visible' });
  });

  /* ---------- Sticky Header ---------- */
  const $win = $(window);
  const $header = $('.sticky-header');
  $win.on('scroll', function () {
    $header.toggleClass('scroll-on', $win.scrollTop() >= 1);
  });

  /* ---------- Owl Carousels ---------- */
  if ($.fn.owlCarousel) {
    // Home 2
    const $home2 = $('.home-slide-2');
    // Only run the carousel when there is more than one slide. A single slide
    // renders as plain HTML; turning it into a looping carousel clones it and
    // fades the headline in and out on every autoplay tick.
    if ($home2.length && $home2.children('.single-slide').length > 1) {
      $home2.addClass('owl-carousel');   // Owl's layout CSS is scoped to .owl-carousel
      // Respect reduced motion: no autoplay and no transitions. style.css turns animations and
      // transitions off for these visitors, so Owl must not wait for one to finish.
      const reduceMotion = window.matchMedia && window.matchMedia('(prefers-reduced-motion: reduce)').matches;

      // Only the visible slide can be tabbed to or read out; Owl leaves the others and its clones reachable.
      const syncSlides = function () {
        setTimeout(function () {
          $home2.find('.owl-item').each(function () { this.inert = !this.classList.contains('active'); });
          $home2.find('.owl-dot').each(function (i) {
            this.setAttribute('aria-label', 'Show slide ' + (i + 1));
            this.setAttribute('aria-current', this.classList.contains('active') ? 'true' : 'false');
          });
        }, 0);
      };
      $home2.on('initialized.owl.carousel changed.owl.carousel refreshed.owl.carousel', syncSlides);

      $home2.owlCarousel({
        items: 1,
        nav: true,
        loop: true,
        dots: true,
        smartSpeed: reduceMotion ? 0 : 450,
        autoplay: !reduceMotion,
        autoplayTimeout: 8000,       // long enough to read a slide
        autoplayHoverPause: true,
        animateOut: reduceMotion ? false : 'fadeOut',
        navText: [
          '<svg viewBox="0 0 24 24" aria-hidden="true"><path d="M15 5l-7 7 7 7"/></svg>',
          '<svg viewBox="0 0 24 24" aria-hidden="true"><path d="M9 5l7 7-7 7"/></svg>'
        ]
      });
      // Owl marks its arrows role="presentation", which hides them from screen readers.
      $home2.find('.owl-prev').removeAttr('role').attr('aria-label', 'Previous slide');
      $home2.find('.owl-next').removeAttr('role').attr('aria-label', 'Next slide');

      if (!reduceMotion) {
        let stopped = false;         // the visitor's choice; focus and hover don't override it
        const $pause = $('<button type="button" class="hero-pause"></button>').appendTo($home2);
        const setStopped = function (value) {
          stopped = value;
          $pause.text(stopped ? 'Play' : 'Pause').attr('aria-label', stopped ? 'Play slideshow' : 'Pause slideshow');
          $home2.trigger(stopped ? 'stop.owl.autoplay' : 'play.owl.autoplay');
        };
        $pause.text('Pause').attr('aria-label', 'Pause slideshow').on('click', function () { setStopped(!stopped); });

        // Hold still while the keyboard is on a slide or a control.
        $home2.on('focusin', function () { $home2.trigger('stop.owl.autoplay'); });
        $home2.on('focusout', function (e) {
          if (!stopped && !this.contains(e.relatedTarget)) { $home2.trigger('play.owl.autoplay'); }
        });

        // Once someone presses play on a video slide, stop rotating until they restart it.
        document.addEventListener('cai:play', function (e) {
          if ($home2.find('iframe').length) { setStopped(true); }
        });
      }
    }

    // Home 3
    const $home3 = $('.banner-slide');
    if ($home3.length) {
      $home3.owlCarousel({
        items: 1,
        nav: true,
        loop: true,
        dots: false,
        autoplay: true,
        smartSpeed: 450,
        animateOut: 'fadeOut',
        navText: [
          "<i class='flaticon-left-arrow'></i>",
          "<i class='flaticon-next-1'></i>"
        ]
      });

      $home3.on('translate.owl.carousel', function () {
        $('.banner-title').removeClass('animated fadeInUp').css('opacity', '0');
        $('.slide-txt p, .slide-txt span').removeClass('animated fadeInLeft').css('opacity', '0');
        $('.slide-txt .custom-btn').removeClass('animated fadeInDown').css('opacity', '0');
        $('.slide-img').removeClass('animated fadeInUp').css('opacity', '0');
      });

      $home3.on('translated.owl.carousel', function () {
        $('.banner-title').addClass('animated fadeInUp').css('opacity', '1');
        $('.slide-txt p, .slide-txt span').addClass('animated fadeInLeft').css('opacity', '1');
        $('.slide-txt .custom-btn').addClass('animated fadeInDown').css('opacity', '1');
        $('.slide-img').addClass('animated fadeInUp').css('opacity', '1'); // fixed
      });
    }

    // “Capabilities” carousel
    const $capabilities = $('.capabilities');
    if ($capabilities.length) {
      $capabilities.owlCarousel({
        margin: 10,
        responsiveClass: true,
        nav: false,
        dots: false,
        loop: true,
        slideTransition: 'linear',
        autoplayTimeout: 4500,
        autoplayHoverPause: true,
        autoplaySpeed: 4500,
        autoplay: true,
        stagePadding: 10,
        responsive: {
          0: {
            items: 1,
            nav: true,
            navText: [
              "<i class='flaticon-right'></i>",
              "<i class='flaticon-right'></i>"
            ]
          },
          600: { items: 3 },
          1000: { items: 4 }
        }
      });
    }

    // Team
    const $team = $('.team-wrap');
    if ($team.length) {
      $team.owlCarousel({
        nav: false,
        dots: false,
        loop: true,
        responsiveClass: true,
        responsive: {
          0: { items: 1, nav: true },
          600: { items: 2 },
          1000: { items: 3 }
        }
      });
    }

    // Quotes
    const $quote = $('.quote-slider');
    if ($quote.length) {
      $quote.owlCarousel({
        nav: false,
        dots: true,
        loop: true,
        autoplay: true,
        center: true,
        responsiveClass: true,
        responsive: {
          0: { items: 1 },
          600: { items: 3 },
          1000: { items: 3 }
        }
      });
    }

    const $quote2 = $('.quote-slider2');
    if ($quote2.length) {
      $quote2.owlCarousel({
        items: 2,
        nav: true,
        navText: [
          "<i class='flaticon-next-1'></i>",
          "<i class='flaticon-previous'></i>"
        ],
        loop: true,
        margin: 40,
        dots: false,
        responsiveClass: true,
        responsive: {
          0: { items: 1 },
          800: { items: 2 },
          1000: { items: 2 }
        }
      });
    }
  }

  /* ---------- WOW ---------- */
  if (typeof WOW === 'function') {
    new WOW({
      offset: 100,
      animateClass: 'animated',
      mobile: true
    }).init();
  }

  /* ---------- CounterUp ---------- */
  if ($.fn.counterUp) {
    $('.counter').counterUp({ delay: 10, time: 1000 });
  }

  /* ---------- Venobox ---------- */
  if ($.fn.venobox) {
    $('.video, .service-video, .bn-video, .faq-popup').venobox({
      share: ['facebook', 'twitter', 'download']
    });
  }

  /* ---------- Isotope ---------- */
  if ($.fn.isotope) {
    const $grid = $('.grid');
    if ($grid.length) {
      $grid.isotope({ itemSelector: '.grid-item', percentPosition: true });
      $('.portfolio-menu').on('click', '.button', function () {
        $grid.isotope({ filter: $(this).attr('data-filter') });
      });
      // Active class toggle
      $('.portfolio-menu').each(function (_, group) {
        const $group = $(group);
        $group.on('click', 'button', function () {
          $group.find('.active').removeClass('active');
          $(this).addClass('active');
        });
      });
    }

    const $masonry = $('.masson-grid');
    if ($masonry.length) {
      $masonry.isotope({
        itemSelector: '.item',
        percentPosition: true,
        masonry: { columnWidth: '.grid-sizer' }
      });
      $('.portfolio-menu.massionary-menu').on('click', '.button', function () {
        $masonry.isotope({ filter: $(this).attr('data-filter') });
      });
    }
  }

  /* ---------- ScrollUp ---------- */
  if ($.scrollUp) {
    $.scrollUp({
      scrollName: 'scrollUp',
      topSpeed: 300,
      animation: 'fade',
      animationInSpeed: 200,
      animationOutSpeed: 200,
      scrollText: ''
    });
  }

  /* ---------- Qty + / - ---------- */
  (function initQty() {
    const $qty = $('.pro-qty');
    if (!$qty.length) return;

    $qty.append('<div class="inc qty-btn">+</div>');
    $qty.append('<div class="dec qty-btn">-</div>');

    $qty.on('click', '.qty-btn', function (e) {
      e.preventDefault();
      const $btn = $(this);
      const $input = $btn.parent().find('input');
      const oldVal = parseFloat($input.val()) || 1;
      const newVal = $btn.hasClass('inc') ? oldVal + 1 : Math.max(1, oldVal - 1);
      $input.val(newVal);
    });
  })();

  /* ---------- jQuery UI: Price Range ---------- */
  if ($.fn.slider && $('#slider-range').length) {
    $('#slider-range').slider({
      range: true,
      min: 0,
      max: 500,
      values: [25, 500],
      slide: function (_e, ui) {
        $('#amount').val('$' + ui.values[0] + ' - $' + ui.values[1]);
      }
    });
    // Initialize display immediately
    const vals = $('#slider-range').slider('values');
    $('#amount').val('$' + vals[0] + ' - $' + vals[1]);
  }

  /* ---------- Checkout Form Toggles ---------- */
  $('#billform-differentswitch').on('change', function () {
    $('.checkout-differentform')[$(this).is(':checked') ? 'slideDown' : 'slideUp']();
  });

  $('.checkout-payment input[type="radio"]').each(function () {
    if ($(this).is(':checked')) {
      $(this).siblings('.pay-option-content').slideDown();
    }
    $(this).siblings('label').on('click', function () {
      $('.checkout-payment input[type="radio"]')
        .prop('checked', false)
        .siblings('.pay-option-content').slideUp();
      $(this).prev('input[type="radio"]')
        .prop('checked', true)
        .siblings('.pay-option-content').slideDown();
    });
  });

})(jQuery);
