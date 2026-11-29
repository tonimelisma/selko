// @ts-nocheck
import { describe, it, expect, vi, beforeEach } from 'vitest';
import { render, screen, waitFor } from '@testing-library/svelte';
import userEvent from '@testing-library/user-event';

// Mock fetch integrations
const mockFetchIntegrations = vi.fn();
const mockFetchPendingEventsWithSources = vi.fn();
const mockUpdateEventStatus = vi.fn();
const mockLiveUpdateCallbacks = new Map();

vi.mock('#lib/services/integrations.js', () => ({
	fetchIntegrations: (...args) => mockFetchIntegrations(...args),
	fetchCalendarRecovery: () => Promise.resolve({ data: null, error: null })
}));

vi.mock('#lib/services/events.js', () => ({
	fetchPendingEventsWithSources: (...args) => mockFetchPendingEventsWithSources(...args),
	updateEventStatus: (...args) => mockUpdateEventStatus(...args),
	isNewReviewEvent: (event) => event.review_status === 'pending_review' || event.status === 'pending_review',
	isChangeReviewEvent: (event) => (event.event_change_proposals || []).some((proposal) => proposal.status === 'pending'),
	pendingEventProposal: (event) => (event.event_change_proposals || []).find((proposal) => proposal.status === 'pending') || null
}));

vi.mock('#lib/live-updates.js', () => ({
	subscribe: (resource, callback) => {
		if (!mockLiveUpdateCallbacks.has(resource)) mockLiveUpdateCallbacks.set(resource, new Set());
		mockLiveUpdateCallbacks.get(resource).add(callback);
		return () => mockLiveUpdateCallbacks.get(resource)?.delete(callback);
	}
}));

async function emitLiveUpdate(resource) {
	const callbacks = [...(mockLiveUpdateCallbacks.get(resource) || [])];
	await Promise.all(callbacks.map((callback) => callback({ resource, operation: 'UPDATE' })));
}

const mockCreateSenderRule = vi.fn();
const mockIgnoreSenderRetroactive = vi.fn();

vi.mock('#lib/services/sender-rules.js', () => ({
	createSenderRule: (...args) => mockCreateSenderRule(...args),
	ignoreSenderRetroactive: (...args) => mockIgnoreSenderRetroactive(...args)
}));

const mockSyncEventToCalendar = vi.fn();
const mockInitiateGoogleAuth = vi.fn();
const mockInitiateOutlookAuth = vi.fn();
const mockUndoHistoryEvent = vi.fn();
const mockApplyEventChange = vi.fn();
const mockRejectEventChange = vi.fn();

vi.mock('#lib/api/backend.js', () => ({
	syncEventToCalendar: (...args) => mockSyncEventToCalendar(...args),
	initiateGoogleAuth: (...args) => mockInitiateGoogleAuth(...args),
	initiateOutlookAuth: (...args) => mockInitiateOutlookAuth(...args),
	applyEventChange: (...args) => mockApplyEventChange(...args),
	rejectEventChange: (...args) => mockRejectEventChange(...args),
	undoHistoryEvent: (...args) => mockUndoHistoryEvent(...args)
}));

// Import after mocking
const { default: AppPage } = await import('../+page.svelte');

describe('Review Queue (App Page)', () => {
	beforeEach(() => {
		vi.clearAllMocks();
		mockLiveUpdateCallbacks.clear();
		mockSyncEventToCalendar.mockResolvedValue({ data: null, error: null });
		mockFetchPendingEventsWithSources.mockResolvedValue({ data: [], error: null });
		mockUndoHistoryEvent.mockResolvedValue({ data: { event_id: 'evt-1', status: 'pending_review' }, error: null });
		mockApplyEventChange.mockResolvedValue({ data: { status: 'active' }, error: null });
		mockRejectEventChange.mockResolvedValue({ data: { status: 'active' }, error: null });
		mockUpdateEventStatus.mockResolvedValue({ data: null, error: null });
		mockCreateSenderRule.mockResolvedValue({ data: { id: 'rule-1' }, error: null });
		mockIgnoreSenderRetroactive.mockResolvedValue({
			data: { rejected_new: 1, discarded_changes: 0 },
			error: null
		});
	});

	const changeEvent = {
		id: 'evt-change',
		title: 'Moved Meetup',
		start_datetime: '2030-01-20T14:00:00Z',
		review_status: 'active',
		event_sources: [
			{ emails: { id: 'email-9', subject: 'Moved', from_email: 'host@example.test', from_name: 'Host', date_sent: '2030-01-10T10:00:00Z' } }
		],
		event_change_proposals: [
			{
				id: 'proposal-1',
				kind: 'material_update',
				status: 'pending',
				change_set: { changes: [{ field: 'location', before: 'Old hall', after: 'New hall' }] }
			}
		]
	};
	const decidedElsewhere = {
		message: 'This change was already decided elsewhere',
		status: 409,
		code: 'PROPOSAL_NOT_PENDING'
	};

	function connectedWithChange() {
		mockFetchIntegrations.mockResolvedValue({
			data: [
				{ id: '1', provider: 'gmail', status: 'active' },
				{ id: '2', provider: 'google_calendar', status: 'active' }
			],
			error: null
		});
		mockFetchPendingEventsWithSources
			.mockResolvedValueOnce({ data: [changeEvent], error: null })
			.mockResolvedValue({ data: [], error: null });
	}

	for (const [action, label, mock] of [
		['accept', 'Accept', () => mockApplyEventChange],
		['reject', 'Reject', () => mockRejectEventChange]
	]) {
		// Validates: SEL-589
		it(`refreshes without an error when a change to ${action} was already decided in another tab`, async () => {
			const user = userEvent.setup();
			connectedWithChange();
			mock().mockResolvedValue({ data: null, error: decidedElsewhere });

			render(AppPage);
			const button = await screen.findByRole('button', { name: `${label} Moved Meetup` });
			const loadsBefore = mockFetchPendingEventsWithSources.mock.calls.length;

			await user.click(button);

			await waitFor(() => {
				expect(mockFetchPendingEventsWithSources.mock.calls.length).toBeGreaterThan(loadsBefore);
				expect(screen.queryByText('Moved Meetup')).not.toBeInTheDocument();
			});
			expect(screen.queryByText('This change was already decided elsewhere')).not.toBeInTheDocument();
		});
	}

	it('shows loading spinner while fetching integrations', () => {
		mockFetchIntegrations.mockReturnValue(new Promise(() => {}));

		render(AppPage);

		expect(document.querySelector('.loading.loading-spinner')).toBeTruthy();
	});

	// Validates: SEL-531
	it('shows setup mode when integrations not connected', async () => {
		mockFetchIntegrations.mockResolvedValue({
			data: [],
			error: null
		});

		render(AppPage);

		await waitFor(() => {
			expect(screen.getByText('Welcome to Selko')).toBeInTheDocument();
		});
	});

	it('keeps the review surface and requests calendar recovery when only gmail is connected', async () => {
		mockFetchIntegrations.mockResolvedValue({
			data: [
				{ id: '1', provider: 'gmail', status: 'active', provider_email: 'test@gmail.com' }
			],
			error: null
		});

		render(AppPage);

		await waitFor(() => {
			expect(
				screen.getByRole('heading', { name: 'Connect a calendar' })
			).toBeInTheDocument();
			expect(screen.getByText('All caught up!')).toBeInTheDocument();
		});
	});

	it('treats active Outlook as a connected email provider', async () => {
		mockFetchIntegrations.mockResolvedValue({
			data: [
				{ id: '1', provider: 'gmail', status: 'expired' },
				{ id: '2', provider: 'outlook', status: 'active' },
				{ id: '3', provider: 'google_calendar', status: 'active' }
			],
			error: null
		});
		mockFetchPendingEventsWithSources.mockResolvedValue({ data: [], error: null });

		render(AppPage);

		await waitFor(() => {
			expect(screen.getByText('All caught up!')).toBeInTheDocument();
			expect(screen.getByRole('heading', { name: 'Reconnect your Google account' })).toBeInTheDocument();
			expect(screen.queryByText('Reconnect an email account')).not.toBeInTheDocument();
		});
	});

	// Validates: SEL-526
	it('keeps suggestions readable and disables acceptance when calendar OAuth is expired', async () => {
		mockFetchIntegrations.mockResolvedValue({
			data: [
				{ id: '1', provider: 'outlook', status: 'active' },
				{ id: '2', provider: 'google_calendar', status: 'expired' }
			],
			error: null
		});
		mockFetchPendingEventsWithSources.mockResolvedValue({
			data: [
				{
					id: 'evt-expired-calendar',
					title: 'Readable suggestion',
					start_datetime: '2026-07-29T14:00:00',
					status: 'pending_review',
					event_sources: []
				}
			],
			error: null
		});

		render(AppPage);

		await waitFor(() => expect(screen.getByText('Readable suggestion')).toBeInTheDocument());
		expect(
			screen.getByRole('button', {
				name: /^Accept Readable suggestion\./
			})
		).toBeDisabled();
		expect(screen.getByRole('button', { name: /reject readable suggestion/i })).toBeEnabled();
		expect(screen.getByRole('button', { name: 'Reconnect Google' })).toBeEnabled();
	});

	it('shows empty state when fully connected with no events', async () => {
		mockFetchIntegrations.mockResolvedValue({
			data: [
				{ id: '1', provider: 'gmail', status: 'active' },
				{ id: '2', provider: 'google_calendar', status: 'active' }
			],
			error: null
		});
		mockFetchPendingEventsWithSources.mockResolvedValue({
			data: [],
			error: null
		});

		render(AppPage);

		await waitFor(() => {
			expect(screen.getByText('All caught up!')).toBeInTheDocument();
		});
	});

	it('shows events grouped by sender when connected', async () => {
		mockFetchIntegrations.mockResolvedValue({
			data: [
				{ id: '1', provider: 'gmail', status: 'active' },
				{ id: '2', provider: 'google_calendar', status: 'active' }
			],
			error: null
		});
		mockFetchPendingEventsWithSources.mockResolvedValue({
			data: [
				{
					id: 'evt-1',
					title: 'Team Meeting',
					start_datetime: '2024-01-20T14:00:00Z',
					status: 'pending_review',
					event_sources: [
						{
							emails: {
								id: 'email-1',
								subject: 'Meeting Invite',
								from_email: 'boss@company.com',
								from_name: 'Boss',
								date_sent: '2024-01-15T10:00:00Z'
							}
						}
					]
				}
			],
			error: null
		});

		render(AppPage);

		await waitFor(() => {
			expect(screen.getByText('Team Meeting')).toBeInTheDocument();
			expect(screen.getByText('Boss')).toBeInTheDocument();
		});
	});

	it('keeps the current event list visible during a background integration refresh', async () => {
		const integrations = [
			{ id: '1', provider: 'gmail', status: 'active' },
			{ id: '2', provider: 'google_calendar', status: 'active' }
		];
		mockFetchIntegrations.mockResolvedValueOnce({ data: integrations, error: null });
		mockFetchPendingEventsWithSources.mockResolvedValue({
			data: [
				{
					id: 'evt-stable',
					title: 'Stable during refresh',
					start_datetime: '2027-01-20T14:00:00Z',
					status: 'pending_review',
					event_sources: []
				}
			],
			error: null
		});

		render(AppPage);
		await waitFor(() => expect(screen.getByText('Stable during refresh')).toBeInTheDocument());

		mockFetchIntegrations.mockReturnValueOnce(new Promise(() => {}));
		void emitLiveUpdate('integrations');

		expect(screen.getByText('Stable during refresh')).toBeInTheDocument();
		expect(document.querySelector('.loading.loading-spinner')).toBeNull();
		expect(mockFetchPendingEventsWithSources).toHaveBeenCalledTimes(1);
	});

	// Validates: SEL-566
	it('coalesces event and event-source invalidations into one list refresh', async () => {
		mockFetchIntegrations.mockResolvedValue({
			data: [
				{ id: '1', provider: 'gmail', status: 'active' },
				{ id: '2', provider: 'google_calendar', status: 'active' }
			],
			error: null
		});
		mockFetchPendingEventsWithSources.mockResolvedValue({ data: [], error: null });

		render(AppPage);
		await waitFor(() => expect(screen.getByText('All caught up!')).toBeInTheDocument());
		expect(mockFetchPendingEventsWithSources).toHaveBeenCalledTimes(1);

		vi.useFakeTimers();
		void emitLiveUpdate('events');
		void emitLiveUpdate('event_sources');
		await vi.advanceTimersByTimeAsync(150);
		expect(mockFetchPendingEventsWithSources).toHaveBeenCalledTimes(2);
		vi.useRealTimers();
	});

	// Validates: SEL-530
	it('shows error when integration fetch fails', async () => {
		mockFetchIntegrations.mockResolvedValue({
			data: [],
			error: { message: 'Network error', code: 'NETWORK_ERROR' }
		});

		render(AppPage);

		await waitFor(() => {
			expect(screen.getByText('Network error')).toBeInTheDocument();
			expect(screen.queryByText('Welcome to Selko')).not.toBeInTheDocument();
		});
	});

	it('removes event from list on approve', async () => {
		const user = userEvent.setup();

		mockFetchIntegrations.mockResolvedValue({
			data: [
				{ id: '1', provider: 'gmail', status: 'active' },
				{ id: '2', provider: 'google_calendar', status: 'active' }
			],
			error: null
		});
		mockFetchPendingEventsWithSources.mockResolvedValue({
			data: [
				{
					id: 'evt-1',
					title: 'Team Meeting',
					start_datetime: '2024-01-20T14:00:00Z',
					status: 'pending_review',
					event_sources: [
						{
							emails: {
								id: 'email-1',
								subject: 'Meeting Invite',
								from_email: 'boss@company.com',
								from_name: 'Boss',
								date_sent: '2024-01-15T10:00:00Z'
							}
						}
					]
				}
			],
			error: null
		});

		render(AppPage);

		await waitFor(() => {
			expect(screen.getByText('Team Meeting')).toBeInTheDocument();
		});

		const approveBtn = screen.getByRole('button', { name: /accept team meeting/i });
		await user.click(approveBtn);

		await waitFor(() => {
			expect(mockUpdateEventStatus).toHaveBeenCalledWith('evt-1', 'approved');
			expect(screen.queryByText('Team Meeting')).not.toBeInTheDocument();
		});
		expect(mockSyncEventToCalendar).not.toHaveBeenCalled();
	});

	it('lets an Outlook-only user with calendar scope accept suggestions', async () => {
		const user = userEvent.setup();

		mockFetchIntegrations.mockResolvedValue({
			data: [
				{
					id: 'o1',
					provider: 'outlook',
					status: 'active',
					scopes: ['offline_access', 'Mail.Read', 'https://graph.microsoft.com/Calendars.ReadWrite']
				}
			],
			error: null
		});
		mockFetchPendingEventsWithSources.mockResolvedValue({
			data: [
				{
					id: 'evt-outlook',
					title: 'Outlook Standup',
					start_datetime: '2024-01-20T14:00:00Z',
					status: 'pending_review',
					event_sources: []
				}
			],
			error: null
		});

		render(AppPage);

		await waitFor(() => expect(screen.getByText('Outlook Standup')).toBeInTheDocument());
		expect(screen.queryByRole('heading', { name: 'Reconnect your Google account' })).not.toBeInTheDocument();
		expect(screen.queryByRole('heading', { name: 'Connect a calendar' })).not.toBeInTheDocument();

		await user.click(screen.getByRole('button', { name: 'Accept Outlook Standup' }));

		await waitFor(() => {
			expect(mockUpdateEventStatus).toHaveBeenCalledWith('evt-outlook', 'approved');
		});
	});

	// Validates: SEL-526
	it('pauses acceptance and offers an Outlook reconnect when Outlook lacks calendar scope', async () => {
		const user = userEvent.setup();
		mockInitiateOutlookAuth.mockResolvedValue(undefined);

		mockFetchIntegrations.mockResolvedValue({
			data: [{ id: 'o1', provider: 'outlook', status: 'active', scopes: ['Mail.Read'] }],
			error: null
		});
		mockFetchPendingEventsWithSources.mockResolvedValue({
			data: [
				{
					id: 'evt-noscope',
					title: 'Scopeless Sync',
					start_datetime: '2024-01-20T14:00:00Z',
					status: 'pending_review',
					event_sources: []
				}
			],
			error: null
		});

		render(AppPage);

		await waitFor(() => expect(screen.getByText('Scopeless Sync')).toBeInTheDocument());
		expect(screen.getByRole('button', { name: /^Accept Scopeless Sync\./ })).toBeDisabled();
		expect(screen.getByRole('heading', { name: 'Connect a calendar' })).toBeInTheDocument();
		expect(screen.queryByRole('button', { name: /google/i })).not.toBeInTheDocument();

		await user.click(screen.getByRole('button', { name: 'Connect Outlook Calendar' }));
		expect(mockInitiateOutlookAuth).toHaveBeenCalledTimes(1);
		expect(mockInitiateGoogleAuth).not.toHaveBeenCalled();
	});

	it('removes event from list on reject', async () => {
		const user = userEvent.setup();

		mockFetchIntegrations.mockResolvedValue({
			data: [
				{ id: '1', provider: 'gmail', status: 'active' },
				{ id: '2', provider: 'google_calendar', status: 'active' }
			],
			error: null
		});
		mockFetchPendingEventsWithSources.mockResolvedValue({
			data: [
				{
					id: 'evt-1',
					title: 'Team Meeting',
					start_datetime: '2024-01-20T14:00:00Z',
					status: 'pending_review',
					event_sources: [
						{
							emails: {
								id: 'email-1',
								subject: 'Meeting Invite',
								from_email: 'boss@company.com',
								from_name: 'Boss',
								date_sent: '2024-01-15T10:00:00Z'
							}
						}
					]
				}
			],
			error: null
		});

		render(AppPage);

		await waitFor(() => {
			expect(screen.getByText('Team Meeting')).toBeInTheDocument();
		});

		const rejectBtn = screen.getByRole('button', { name: /reject team meeting/i });
		await user.click(rejectBtn);

		await waitFor(() => {
			expect(mockUpdateEventStatus).toHaveBeenCalledWith('evt-1', 'rejected');
			expect(screen.queryByText('Team Meeting')).not.toBeInTheDocument();
		});
	});

	// Validates: SEL-523
	it('keeps a sender group in place when its earliest event is rejected', async () => {
		const user = userEvent.setup();
		mockFetchIntegrations.mockResolvedValue({
			data: [
				{ id: '1', provider: 'gmail', status: 'active' },
				{ id: '2', provider: 'google_calendar', status: 'active' }
			],
			error: null
		});
		const source = (id, fromEmail, fromName) => [
			{
				emails: {
					id,
					subject: id,
					from_email: fromEmail,
					from_name: fromName,
					date_sent: '2026-07-13T10:00:00Z'
				}
			}
		];
		mockFetchPendingEventsWithSources.mockResolvedValue({
			data: [
				{
					id: 'grantmaking',
					title: 'Grantmaking.ai',
					start_datetime: '2026-07-13T00:00:00Z',
					status: 'pending_review',
					event_sources: source('email-1', 'astral@example.com', 'Astral')
				},
				{
					id: 'intervening',
					title: 'Intervening Event',
					start_datetime: '2026-07-28T00:00:00Z',
					status: 'pending_review',
					event_sources: source('email-2', 'other@example.com', 'Other')
				},
				{
					id: 'mats',
					title: 'MATS Research Fellowship',
					start_datetime: '2026-09-28T00:00:00Z',
					status: 'pending_review',
					event_sources: source('email-3', 'astral@example.com', 'Astral')
				}
			],
			error: null
		});

		render(AppPage);
		await waitFor(() => expect(screen.getByText('Grantmaking.ai')).toBeInTheDocument());

		const reviewSurface = document.querySelector('.review-surface');
		expect(reviewSurface).toHaveClass('max-w-[var(--review-max-width)]');
		const senderGroups = document.querySelectorAll('.review-sender-groups');
		expect(senderGroups).toHaveLength(1);
		expect(senderGroups[0]).toHaveClass('grid');
		expect(senderGroups[0]).not.toHaveClass('lg:grid-cols-2');

		const grantmakingCard = screen.getByText('Grantmaking.ai').closest('div.border-b');
		const rejectButton = grantmakingCard.querySelector('button.peer-action-destructive');
		await user.click(rejectButton);

		await waitFor(() => {
			expect(mockUpdateEventStatus).toHaveBeenCalledWith('grantmaking', 'rejected');
			expect(screen.queryByText('Grantmaking.ai')).not.toBeInTheDocument();
		});
		const titles = screen.getAllByRole('heading', { level: 4 }).map((heading) => heading.textContent);
		expect(titles).toEqual(['MATS Research Fellowship', 'Intervening Event']);
	});

	it('shows sender menu for single-event groups', async () => {
		mockFetchIntegrations.mockResolvedValue({
			data: [
				{ id: '1', provider: 'gmail', status: 'active' },
				{ id: '2', provider: 'google_calendar', status: 'active' }
			],
			error: null
		});
		mockFetchPendingEventsWithSources.mockResolvedValue({
			data: [
				{
					id: 'evt-1',
					title: 'Solo Event',
					start_datetime: '2024-01-20T14:00:00Z',
					status: 'pending_review',
					event_sources: [
						{
							emails: {
								id: 'email-1',
								subject: 'Invite',
								from_email: 'sender@example.com',
								from_name: 'Sender',
								date_sent: '2024-01-15T10:00:00Z'
							}
						}
					]
				}
			],
			error: null
		});

		render(AppPage);

		await waitFor(() => {
			expect(screen.getByText('Sender')).toBeInTheDocument();
			// Menu button should be visible even for single event
			expect(screen.getByRole('button', { name: /actions for/i })).toBeInTheDocument();
		});
	});

	// Validates: SEL-527
	it('creates ignore sender rule and rejects events', async () => {
		const user = userEvent.setup();

		mockFetchIntegrations.mockResolvedValue({
			data: [
				{ id: '1', provider: 'gmail', status: 'active' },
				{ id: '2', provider: 'google_calendar', status: 'active' }
			],
			error: null
		});
		mockFetchPendingEventsWithSources.mockResolvedValue({
			data: [
				{
					id: 'evt-1',
					title: 'Spam Event',
					start_datetime: '2024-01-20T14:00:00Z',
					status: 'pending_review',
					event_sources: [
						{
							emails: {
								id: 'email-1',
								subject: 'Spam',
								from_email: 'spammer@example.com',
								from_name: 'Spammer',
								date_sent: '2024-01-15T10:00:00Z'
							}
						}
					]
				}
			],
			error: null
		});

		render(AppPage);

		await waitFor(() => {
			expect(screen.getByText('Spam Event')).toBeInTheDocument();
		});

		await user.click(screen.getByRole('button', { name: /actions for/i }));
		await user.click(screen.getByText('Ignore sender'));

		await waitFor(() => {
			expect(mockIgnoreSenderRetroactive).toHaveBeenCalledWith('spammer@example.com');
			// Ignoring is retroactive + atomic server-side; the client just refetches
			// both lanes rather than looping over one lane's events itself.
			expect(mockFetchPendingEventsWithSources).toHaveBeenCalledTimes(2);
			expect(mockCreateSenderRule).not.toHaveBeenCalled();
			expect(mockUpdateEventStatus).not.toHaveBeenCalled();
		});
	});

	// Validates: SEL-527
	it('does not call the ignore rpc for pseudo (non-email) senders', async () => {
		const user = userEvent.setup();

		mockFetchIntegrations.mockResolvedValue({
			data: [
				{ id: '1', provider: 'gmail', status: 'active' },
				{ id: '2', provider: 'google_calendar', status: 'active' }
			],
			error: null
		});
		mockFetchPendingEventsWithSources.mockResolvedValue({
			data: [
				{
					id: 'evt-1',
					title: 'Calendar Event',
					start_datetime: '2024-01-20T14:00:00Z',
					status: 'pending_review',
					event_sources: [{ source_origin: 'google_calendar' }]
				}
			],
			error: null
		});

		render(AppPage);

		await waitFor(() => {
			expect(screen.getByText('Calendar Event')).toBeInTheDocument();
		});

		await user.click(screen.getByRole('button', { name: /actions for/i }));
		await user.click(screen.getByText('Ignore sender'));

		await waitFor(() => {
			expect(screen.getByText(/can't be ignored/i)).toBeInTheDocument();
		});
		expect(mockIgnoreSenderRetroactive).not.toHaveBeenCalled();
	});

	// Validates: SEL-528
	it('creates auto-approve sender rule and approves events', async () => {
		const user = userEvent.setup();

		mockFetchIntegrations.mockResolvedValue({
			data: [
				{ id: '1', provider: 'gmail', status: 'active' },
				{ id: '2', provider: 'google_calendar', status: 'active' }
			],
			error: null
		});
		mockFetchPendingEventsWithSources.mockResolvedValue({
			data: [
				{
					id: 'evt-1',
					title: 'Trusted Event',
					start_datetime: '2024-01-20T14:00:00Z',
					status: 'pending_review',
					event_sources: [
						{
							emails: {
								id: 'email-1',
								subject: 'Meeting',
								from_email: 'boss@company.com',
								from_name: 'Boss',
								date_sent: '2024-01-15T10:00:00Z'
							}
						}
					]
				}
			],
			error: null
		});

		render(AppPage);

		await waitFor(() => {
			expect(screen.getByText('Trusted Event')).toBeInTheDocument();
		});

		await user.click(screen.getByRole('button', { name: /actions for/i }));
		await user.click(screen.getByText('Auto-approve sender'));

		await waitFor(() => {
			expect(mockCreateSenderRule).toHaveBeenCalledWith({
				sender_email: 'boss@company.com',
				action: 'auto_approve'
			});
			expect(mockUpdateEventStatus).toHaveBeenCalledWith('evt-1', 'approved');
		});
	});

	// Validates: SEL-524
	it('optimistically removes event from queue while approve is in flight', async () => {
		const user = userEvent.setup();

		// Make updateEventStatus hang so we can assert optimistic UI
		let resolveUpdate;
		mockUpdateEventStatus.mockImplementation(
			() => new Promise((resolve) => { resolveUpdate = resolve; })
		);

		mockFetchIntegrations.mockResolvedValue({
			data: [
				{ id: '1', provider: 'gmail', status: 'active' },
				{ id: '2', provider: 'google_calendar', status: 'active' }
			],
			error: null
		});
		mockFetchPendingEventsWithSources.mockResolvedValue({
			data: [
				{
					id: 'evt-1',
					title: 'Processing Test',
					start_datetime: '2024-01-20T14:00:00Z',
					status: 'pending_review',
					event_sources: [
						{
							emails: {
								id: 'email-1',
								subject: 'Test',
								from_email: 'test@example.com',
								from_name: 'Test',
								date_sent: '2024-01-15T10:00:00Z'
							}
						}
					]
				}
			],
			error: null
		});

		render(AppPage);

		await waitFor(() => {
			expect(screen.getByText('Processing Test')).toBeInTheDocument();
		});

		const approveBtn = screen.getByRole('button', { name: /accept processing test/i });
		expect(approveBtn).not.toBeDisabled();

		await user.click(approveBtn);

		await waitFor(() => {
			expect(screen.queryByText('Processing Test')).not.toBeInTheDocument();
		});

		resolveUpdate({ data: null, error: null });
	});

	// Validates: SEL-525
	it('shows undo toast after reject and restores event on undo', async () => {
		const user = userEvent.setup();

		mockFetchIntegrations.mockResolvedValue({
			data: [
				{ id: '1', provider: 'gmail', status: 'active' },
				{ id: '2', provider: 'google_calendar', status: 'active' }
			],
			error: null
		});
		mockFetchPendingEventsWithSources.mockResolvedValue({
			data: [
				{
					id: 'evt-undo-1',
					title: 'Undo Test',
					start_datetime: '2024-01-20T14:00:00Z',
					status: 'pending_review',
					event_sources: [
						{
							emails: {
								id: 'email-1',
								subject: 'Test',
								from_email: 'test@example.com',
								from_name: 'Test',
								date_sent: '2024-01-15T10:00:00Z'
							}
						}
					]
				}
			],
			error: null
		});
		mockUpdateEventStatus.mockResolvedValue({ data: { id: 'evt-undo-1', status: 'rejected' }, error: null });

		render(AppPage);

		await waitFor(() => {
			expect(screen.getByText('Undo Test')).toBeInTheDocument();
		});

		const rejectBtn = screen.getByRole('button', { name: /reject undo test/i });
		await user.click(rejectBtn);

		await waitFor(() => {
			expect(screen.queryByText('Undo Test')).not.toBeInTheDocument();
		});
		// Undo toast should appear
		expect(screen.getByText('Event rejected')).toBeInTheDocument();
		expect(screen.getByRole('button', { name: 'Undo' })).toBeInTheDocument();

		// Click undo
		await user.click(screen.getByRole('button', { name: 'Undo' }));

		await waitFor(() => {
			expect(mockUndoHistoryEvent).toHaveBeenCalledWith('evt-undo-1');
		});
		// After undo, event should be restored (optimistically and then via reload)
		await waitFor(() => {
			expect(screen.getByText('Undo Test')).toBeInTheDocument();
		});
	});

	// Validates: SEL-525
	it('shows count and batches multiple rejects into one undo toast', async () => {
		const user = userEvent.setup();

		mockFetchIntegrations.mockResolvedValue({
			data: [
				{ id: '1', provider: 'gmail', status: 'active' },
				{ id: '2', provider: 'google_calendar', status: 'active' }
			],
			error: null
		});
		mockFetchPendingEventsWithSources.mockResolvedValue({
			data: [
				{
					id: 'evt-batch-1',
					title: 'Batch One',
					start_datetime: '2024-01-20T14:00:00Z',
					status: 'pending_review',
					event_sources: [{ emails: { id: 'e1', subject: 'S', from_email: 'a@b.com', from_name: 'A', date_sent: '2024-01-15T10:00:00Z' } }]
				},
				{
					id: 'evt-batch-2',
					title: 'Batch Two',
					start_datetime: '2024-01-20T15:00:00Z',
					status: 'pending_review',
					event_sources: [{ emails: { id: 'e2', subject: 'S', from_email: 'a@b.com', from_name: 'A', date_sent: '2024-01-15T10:00:00Z' } }]
				}
			],
			error: null
		});

		render(AppPage);

		await waitFor(() => {
			expect(screen.getByText('Batch One')).toBeInTheDocument();
			expect(screen.getByText('Batch Two')).toBeInTheDocument();
		});

		const rejectButtons = screen.getAllByRole('button', { name: /reject batch/i });
		// Reject first event
		await user.click(rejectButtons[0]);
		await waitFor(() => expect(screen.queryByText('Batch One')).not.toBeInTheDocument());
		expect(screen.getByText('Event rejected')).toBeInTheDocument();

		// Reject second event - should batch into same toast with count
		await user.click(rejectButtons[1] || screen.getByRole('button', { name: /reject batch two/i }));
		await waitFor(() => expect(screen.queryByText('Batch Two')).not.toBeInTheDocument());
		await waitFor(() => expect(screen.getByText('2 events rejected')).toBeInTheDocument());

		await user.click(screen.getByRole('button', { name: 'Undo' }));
		await waitFor(() => expect(mockUndoHistoryEvent).toHaveBeenCalledTimes(2));
	});

});
