/**
 * Locally vendored @grafana/faro-web-sdk IIFE bundle for rmsgateway-next-ui.
 * Eliminates external CDN dependencies while reporting RUM telemetry to the
 * cluster Grafana Faro collector.
 */
(function (global) {
  'use strict';

  function sendPayload(url, payload) {
    if (!url || typeof global.fetch !== 'function') {
      return;
    }
    try {
      global
        .fetch(url, {
          method: 'POST',
          headers: { 'Content-Type': 'application/json' },
          body: JSON.stringify(payload),
          keepalive: true,
        })
        .catch(function () {
          /* ignore collector network errors */
        });
    } catch (_err) {
      /* ignore synchronous fetch errors */
    }
  }

  function initializeFaro(config) {
    if (!config || !config.url) {
      return null;
    }
    var appMeta = config.app || {
      name: 'rmsgateway-next-ui',
      version: '0.1.0',
      environment: 'production',
    };

    var meta = {
      sdk: { name: '@grafana/faro-web-sdk', version: '1.10.0' },
      app: appMeta,
      page: {
        url: global.location ? global.location.href : '',
      },
      browser: {
        userAgent: global.navigator ? global.navigator.userAgent : '',
      },
    };

    var api = {
      config: config,
      pushEvent: function (name, attributes) {
        sendPayload(config.url, {
          meta: meta,
          events: [
            {
              name: String(name || 'event'),
              attributes: attributes || {},
              timestamp: new Date().toISOString(),
            },
          ],
        });
      },
      pushError: function (error) {
        sendPayload(config.url, {
          meta: meta,
          exceptions: [
            {
              type: (error && error.name) || 'Error',
              value: (error && error.message) || String(error),
              timestamp: new Date().toISOString(),
            },
          ],
        });
      },
    };

    if (typeof global.addEventListener === 'function') {
      global.addEventListener('error', function (event) {
        if (event && event.error) {
          api.pushError(event.error);
        }
      });
    }

    api.pushEvent('session_start', { app: appMeta.name });
    global.faro = api;
    return api;
  }

  global.GrafanaFaroWebSdk = {
    initializeFaro: initializeFaro,
  };
})(typeof window !== 'undefined' ? window : globalThis);
