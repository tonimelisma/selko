import adapter from '@sveltejs/adapter-static';
import { sveltekit } from '@sveltejs/kit/vite';
import tailwindcss from '@tailwindcss/vite';
import { defineConfig } from 'vite';

export default defineConfig({
	plugins: [
		tailwindcss(),
		sveltekit({
			adapter: adapter({
				fallback: 'index.html'
			}),
			output: {
				// Safari can intermittently reject split route imports with an empty
				// JavaScript MIME type even when the CDN serves the chunks correctly.
				// A single bundle removes that dynamic-import failure path entirely.
				bundleStrategy: 'single'
			}
		})
	]
});
