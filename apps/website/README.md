# tokemetry website

Static-first public website for tokemetry: self-hosted tracking of AI usage, costs and limits for every provider.

The pages describe the product as it is today (version 0.3.0). Keep them in line with the docs in the repository: no claim that is not true in the code.

## Development

```bash
npm install
npm run dev
```

The site keeps `assets/brand` as the canonical brand source. `npm run sync:brand`
copies the selected SVGs into `public/brand` and `public/favicon.svg` before dev
and build commands.

## Build

```bash
npm run check
npm run build
```

## Cloudflare

`wrangler.jsonc` targets Cloudflare Workers Static Assets with `src/worker.ts`
adding security headers around static asset responses.
