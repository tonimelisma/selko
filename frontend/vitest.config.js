import { defineConfig } from 'vitest/config';
import { svelte } from '@sveltejs/vite-plugin-svelte';

export default defineConfig({
	plugins: [
		svelte({
			// The app's options live in vite.config.js (SvelteKit 3 has no svelte.config.js).
			configFile: false,
			compilerOptions: {
				// Enable runes for Svelte 5
				runes: true
			}
		})
	],
	test: {
		include: ['src/**/*.{test,spec}.{js,ts}', 'tests/**/*.{test,spec}.{js,ts}'],
		exclude: ['tests/e2e/**'],
		globals: true,
		environment: 'jsdom',
		testTimeout: 20000,
		// Pin test-time env so CI (which has no frontend/.env) matches local runs:
		// tests assert absolute API URLs.
		env: {
			VITE_API_URL: 'http://localhost:8000'
		},
		setupFiles: ['./vitest.setup.js'],
		coverage: {
			provider: 'v8',
			reporter: ['text', 'json', 'html'],
			include: ['src/lib/**/*.js'],
			exclude: ['src/lib/**/*.test.js', 'src/lib/**/*.spec.js']
		},
		alias: {
			'#lib': new URL('./src/lib', import.meta.url).pathname,
			'$app/navigation': new URL('./vitest.setup.js', import.meta.url).pathname,
			'$app/state': new URL('./vitest.app-state.js', import.meta.url).pathname
		}
	},
	resolve: {
		conditions: ['browser']
	},
	// Ensure intl-messageformat and related packages resolve correctly in test environment
	ssr: {
		noExternal: ['svelte-i18n', 'intl-messageformat', '@formatjs/icu-messageformat-parser', '@formatjs/fast-memoize', '@formatjs/ecma402-abstract']
	}
});
