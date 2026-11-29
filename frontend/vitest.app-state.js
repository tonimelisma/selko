// $app/state for unit tests: its own module, so a test can mock it apart from
// $app/navigation (which resolves to vitest.setup.js). A plain object; a test
// that needs other values mocks the module itself.
export const page = {
	url: new URL('http://localhost'),
	params: {},
	route: { id: '' },
	status: 200,
	error: null,
	data: {},
	form: null
};
