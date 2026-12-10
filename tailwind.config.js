/** Attenova Tailwind config (v11.0 offline fix).
 *
 * The UI used to load Tailwind from the Play CDN at runtime
 * (https://cdn.tailwindcss.com), so every page rendered unstyled
 * with no internet. The CSS is now compiled once, locally, into
 * app/static/css/tailwind.css and served like any other static file.
 *
 * Rebuild with (from the project root):
 *   tailwindcss -c tailwind.config.js \
 *     -i app/static/css/tailwind-input.css \
 *     -o app/static/css/tailwind.css --minify
 */
/** @type {import('tailwindcss').Config} */
module.exports = {
  content: [
    "./app/templates/**/*.html",
    "./app/static/js/**/*.js",
  ],
  theme: {
    extend: {
      colors: {
        iba: {
          blue: '#003366',
          gold: '#D4AF37',
          dark: '#0A192F',
          accent: '#0D9488',
        },
      },
    },
  },
  plugins: [],
};
