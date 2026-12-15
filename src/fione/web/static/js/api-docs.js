// The API reference page (/api/docs): a file, so that the page's policy needs no inline script.
"use strict";
const page = document.getElementById("swagger-ui");
SwaggerUIBundle({
  url: page.dataset.schema,
  dom_id: "#swagger-ui",
  layout: "BaseLayout",
  deepLinking: true,
  showExtensions: true,
  showCommonExtensions: true,
  validatorUrl: null, // no validator badge: it would be fetched from another site
  oauth2RedirectUrl: window.location.origin + page.dataset.oauth2Redirect,
  presets: [SwaggerUIBundle.presets.apis],
});
