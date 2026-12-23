from django.urls import path

from . import views

urlpatterns = [
    path("hello", views.hello, name="hello"),
    # Authorization check for Caddy's forward_auth on /media/* (Phase 7).
    # Returns 204 only for a logged-in, active member; Caddy serves the file
    # only on that 2xx, so uploaded media isn't world-readable.
    path("media-auth/", views.media_auth, name="media-auth"),
    # Public liveness probe for uptime monitoring (Phase 7). 200 = Caddy +
    # gunicorn + database all alive; polled by deploy/healthcheck.sh.
    path("healthz/", views.healthz, name="healthz"),
    # Which release the running backend container was built from (issue #104).
    # Staff-only, unlike healthz — see the view for why the version doesn't
    # belong on an anonymous endpoint.
    path("version/", views.version, name="version"),
    # Timeline
    path("feed/", views.FeedView.as_view(), name="feed"),
    path("posts/", views.PostCreateView.as_view(), name="post-create"),
    # Single post by id — the permalink endpoint a notification deep-links to.
    path("posts/<int:pk>/", views.PostDetailView.as_view(), name="post-detail"),
    path(
        "posts/<int:pk>/comments/",
        views.PostCommentsView.as_view(),
        name="post-comments",
    ),
    # A single comment — owner-only edit/delete (issue #128). Keyed on the
    # comment id alone, not nested under its post: the post is reachable from
    # the comment and the visibility gate consults it anyway, so a post id in
    # the path would be a second thing to keep consistent. Same shape as the
    # comment reaction routes below.
    path(
        "comments/<int:pk>/",
        views.CommentDetailView.as_view(),
        name="comment-detail",
    ),
    # Reactions (Phase 7b; messages added in 9b M2): POST <path>/react/ toggles;
    # GET <path>/reactions/ lists who reacted. Post and comment reactors are
    # pruned to the viewer's visibility; a message's aren't — see
    # ``MessageReactionView`` for why a chat needs no pruning.
    path(
        "posts/<int:pk>/react/",
        views.PostReactionView.as_view(),
        name="post-react",
    ),
    path(
        "posts/<int:pk>/reactions/",
        views.PostReactionView.as_view(),
        name="post-reactions",
    ),
    path(
        "comments/<int:pk>/react/",
        views.CommentReactionView.as_view(),
        name="comment-react",
    ),
    path(
        "comments/<int:pk>/reactions/",
        views.CommentReactionView.as_view(),
        name="comment-reactions",
    ),
    # Message reactions are keyed on the message id alone, not nested under the
    # conversation like edit/delete are. The conversation is reachable from the
    # message and the gate consults it anyway, so a conversation id in the path
    # would be a second thing to keep consistent and nothing to check against.
    path(
        "messages/<int:pk>/react/",
        views.MessageReactionView.as_view(),
        name="message-react",
    ),
    path(
        "messages/<int:pk>/reactions/",
        views.MessageReactionView.as_view(),
        name="message-reactions",
    ),
    # People
    path("users/", views.UserListView.as_view(), name="user-list"),
    # Finding people: by full name, or by the invite link / QR code they share.
    path(
        "users/search/",
        views.PeopleSearchView.as_view(),
        name="people-search",
    ),
    path("invite-link/", views.InviteLinkView.as_view(), name="invite-link"),
    path(
        "invites/<str:code>/",
        views.InviteDetailView.as_view(),
        name="invite-detail",
    ),
    path("users/<int:pk>/", views.UserDetailView.as_view(), name="user-detail"),
    path(
        "users/<int:pk>/posts/",
        views.UserPostsView.as_view(),
        name="user-posts",
    ),
    path(
        "users/<int:pk>/connect/",
        views.ConnectView.as_view(),
        name="user-connect",
    ),
    # Ask to be notified when this person posts, or stop (issue #382). Shaped
    # like connect/ and block/ above because it sits beside them on a profile —
    # but it is a *notification* subscription, not a relationship: it grants no
    # access and requires an existing connection. See ``FollowView``.
    path(
        "users/<int:pk>/follow/",
        views.FollowView.as_view(),
        name="user-follow",
    ),
    path(
        "users/<int:pk>/block/",
        views.BlockView.as_view(),
        name="user-block",
    ),
    path("blocks/", views.BlockedPeopleView.as_view(), name="blocked-people"),
    path(
        "users/<int:pk>/disconnect-impact/",
        views.DisconnectImpactView.as_view(),
        name="disconnect-impact",
    ),
    # Incoming connection requests (people asking to connect) + approve/reject.
    path(
        "connection-requests/",
        views.ConnectionRequestListView.as_view(),
        name="connection-request-list",
    ),
    path(
        "connection-requests/<int:pk>/approve/",
        views.ConnectionRequestActionView.as_view(action="approve"),
        name="connection-request-approve",
    ),
    path(
        "connection-requests/<int:pk>/reject/",
        views.ConnectionRequestActionView.as_view(action="reject"),
        name="connection-request-reject",
    ),
    # Direct messaging (Phase 5)
    path(
        "conversations/",
        views.ConversationListCreateView.as_view(),
        name="conversation-list",
    ),
    path(
        "conversations/<int:pk>/",
        views.ConversationDetailView.as_view(),
        name="conversation-detail",
    ),
    path(
        "conversations/<int:pk>/participants/",
        views.ConversationParticipantsView.as_view(),
        name="conversation-participants",
    ),
    path(
        "conversations/<int:pk>/leave/",
        views.ConversationLeaveView.as_view(),
        name="conversation-leave",
    ),
    path(
        "conversations/<int:pk>/messages/",
        views.ConversationMessagesView.as_view(),
        name="conversation-messages",
    ),
    path(
        "conversations/<int:pk>/messages/<int:message_id>/",
        views.MessageDetailView.as_view(),
        name="message-detail",
    ),
    path(
        "conversations/<int:pk>/read/",
        views.ConversationReadView.as_view(),
        name="conversation-read",
    ),
    path(
        "conversations/<int:pk>/mute/",
        views.ConversationMuteView.as_view(),
        name="conversation-mute",
    ),
    # Phase 10b: what this thread's notification should say. Called by the iOS
    # notification service extension with its own scoped credential, never by
    # the app — see api/push_preview.py.
    path(
        "conversations/<int:pk>/push-preview/",
        views.ConversationPushPreviewView.as_view(),
        name="conversation-push-preview",
    ),
    path(
        "messages/unread-count/",
        views.UnreadMessageCountView.as_view(),
        name="unread-message-count",
    ),
    # Groups (Phase 6)
    path("groups/", views.GroupListCreateView.as_view(), name="group-list"),
    path(
        "groups/<int:pk>/",
        views.GroupDetailView.as_view(),
        name="group-detail",
    ),
    path(
        "groups/<int:pk>/posts/",
        views.GroupPostsView.as_view(),
        name="group-posts",
    ),
    path(
        "groups/<int:pk>/members/",
        views.GroupMembersView.as_view(),
        name="group-members",
    ),
    path(
        "groups/<int:pk>/members/<int:user_id>/",
        views.GroupMemberDetailView.as_view(),
        name="group-member-detail",
    ),
    path(
        "groups/<int:pk>/members/<int:user_id>/role/",
        views.GroupMemberRoleView.as_view(),
        name="group-member-role",
    ),
    # Incoming group invitations (people inviting *you*) + accept/reject.
    path(
        "group-invites/",
        views.GroupInviteListView.as_view(),
        name="group-invite-list",
    ),
    path(
        "group-invites/<int:pk>/accept/",
        views.GroupInviteActionView.as_view(action="accept"),
        name="group-invite-accept",
    ),
    path(
        "group-invites/<int:pk>/reject/",
        views.GroupInviteActionView.as_view(action="reject"),
        name="group-invite-reject",
    ),
    # Notifications / activity centre (Phase 8). List is newest-first + paginated;
    # unread-count drives the nav bell badge; seen clears the badge (keeping the
    # items); addressed dulls one on click-through; preferences are per-kind mutes.
    path(
        "notifications/",
        views.NotificationListView.as_view(),
        name="notification-list",
    ),
    path(
        "notifications/unread-count/",
        views.NotificationUnreadCountView.as_view(),
        name="notification-unread-count",
    ),
    path(
        "notifications/seen/",
        views.NotificationSeenView.as_view(),
        name="notification-seen",
    ),
    path(
        "notifications/<int:pk>/addressed/",
        views.NotificationAddressedView.as_view(),
        name="notification-addressed",
    ),
    path(
        "notification-preferences/",
        views.NotificationPreferencesView.as_view(),
        name="notification-preferences",
    ),
    # Group events & planning calendar (Phase 8b). A group's events (list/create),
    # a single event (detail/edit/delete + cancel), RSVPs, advisory polls
    # (create/detail/vote/close/delete) and the organiser's finalise decision, the
    # per-group month-grid window, and the personal cross-group calendar union.
    path(
        "groups/<int:gid>/events/",
        views.GroupEventsView.as_view(),
        name="group-events",
    ),
    path(
        "groups/<int:gid>/calendar/",
        views.GroupCalendarView.as_view(),
        name="group-calendar",
    ),
    path("events/<int:pk>/", views.EventDetailView.as_view(), name="event-detail"),
    path(
        "events/<int:pk>/cancel/",
        views.EventCancelView.as_view(),
        name="event-cancel",
    ),
    # "Remind people who haven't answered" (issue #417): the reminder panel
    # (GET) and a send (POST), organisers only, rate-limited per target.
    path(
        "events/<int:pk>/remind/",
        views.EventRemindView.as_view(),
        name="event-remind",
    ),
    # "Add to my calendar" (issue #418): the event as a one-off .ics file.
    path(
        "events/<int:pk>/ics/",
        views.EventIcsView.as_view(),
        name="event-ics",
    ),
    # Co-organisers (issue #419): the organiser adds one by user id; the
    # organiser removes one, or a co-organiser steps down, by the same id.
    path(
        "events/<int:pk>/co-organisers/",
        views.EventCoOrganisersView.as_view(),
        name="event-co-organisers",
    ),
    path(
        "events/<int:pk>/co-organiser-candidates/",
        views.EventCoOrganiserCandidatesView.as_view(),
        name="event-co-organiser-candidates",
    ),
    path(
        "events/<int:pk>/co-organisers/<int:user_id>/",
        views.EventCoOrganiserDetailView.as_view(),
        name="event-co-organiser-detail",
    ),
    # An event's comment thread and its reactions — the same route shapes as a
    # post's, because they are the same features on a different target. Editing,
    # deleting and reacting to an individual comment all go through the existing
    # ``comments/<pk>/`` routes above, which never needed to know what the
    # comment hangs off.
    path(
        "events/<int:pk>/comments/",
        views.EventCommentsView.as_view(),
        name="event-comments",
    ),
    path(
        "events/<int:pk>/react/",
        views.EventReactionView.as_view(),
        name="event-react",
    ),
    path(
        "events/<int:pk>/reactions/",
        views.EventReactionView.as_view(),
        name="event-reactions",
    ),
    path(
        "events/<int:pk>/rsvp/",
        views.EventRSVPView.as_view(),
        name="event-rsvp",
    ),
    path(
        "events/<int:pk>/rsvps/",
        views.EventRSVPListView.as_view(),
        name="event-rsvps",
    ),
    # The event's photo album: list (pruned to the viewer's connections, paged)
    # and add. Removing one photo hangs off the photo's own id rather than the
    # event's, matching ``comments/<pk>/`` — the row already knows which event
    # it belongs to, and a nested route would invite a second copy of the gate.
    path(
        "events/<int:pk>/photos/",
        views.EventPhotosView.as_view(),
        name="event-photos",
    ),
    path(
        "event-photos/<int:pk>/",
        views.EventPhotoDetailView.as_view(),
        name="event-photo-detail",
    ),
    path(
        "events/<int:pk>/polls/",
        views.EventPollsView.as_view(),
        name="event-polls",
    ),
    path(
        "events/<int:pk>/finalise/",
        views.EventFinaliseView.as_view(),
        name="event-finalise",
    ),
    path("polls/<int:pk>/", views.PollDetailView.as_view(), name="poll-detail"),
    path(
        "polls/<int:pk>/vote/",
        views.PollVoteView.as_view(),
        name="poll-vote",
    ),
    path(
        "polls/<int:pk>/close/",
        views.PollCloseView.as_view(),
        name="poll-close",
    ),
    path(
        "polls/<int:pk>/reopen/",
        views.PollReopenView.as_view(),
        name="poll-reopen",
    ),
    path("calendar/", views.PersonalCalendarView.as_view(), name="personal-calendar"),
    # Register/unregister this device for push notifications (Phase 9). The app
    # POSTs on login + each launch and DELETEs on logout; sending arrives in
    # Milestone D.
    path(
        "push-tokens/",
        views.DevicePushTokenView.as_view(),
        name="push-token",
    ),
    # Report a post/comment for the maintainer to review (Phase 7 takedown path).
    path("reports/", views.ReportCreateView.as_view(), name="report-create"),
    # Delete your own account + all your data (Phase 7 delete-my-data path).
    path(
        "account/delete/",
        views.DeleteAccountView.as_view(),
        name="account-delete",
    ),
]
