/**
 * Preload the JavaScript bundle as a classic script resource, never as a module.
 *
 * Safari can cancel `<link rel="modulepreload">` fetches; the matching import
 * then fails with an empty MIME type and the app paints a client-side 500.
 * SvelteKit 3 always emits modulepreload for JavaScript, so this hook declines
 * those preloads and adds `rel="preload" as="script"` links for the same files
 * (crossorigin, so the module import reuses the preloaded response).
 * `scripts/verify-single-bundle.mjs` asserts the built HTML after every build.
 *
 * @type {import('@sveltejs/kit/hooks').Handle}
 */
export async function handle({ event, resolve }) {
	/** @type {string[]} */
	const scripts = [];
	return resolve(event, {
		preload: ({ type, path }) => {
			if (type === 'js') {
				scripts.push(path);
				return false;
			}
			return type === 'css';
		},
		transformPageChunk: ({ html }) => {
			if (scripts.length === 0 || !html.includes('</head>')) return html;
			const links = scripts
				.splice(0)
				.map((path) => `<link href="${path}" rel="preload" as="script" crossorigin="anonymous">`)
				.join('\n\t\t');
			return html.replace('</head>', `\t${links}\n\t</head>`);
		}
	});
}
