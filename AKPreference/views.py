import hashlib

from django import forms
from django.conf import settings
from django.contrib import messages
from django.contrib.messages.views import SuccessMessageMixin
from django.db.models import Exists, OuterRef, Subquery
from django.shortcuts import get_object_or_404, redirect
from django.urls import reverse, reverse_lazy
from django.utils.translation import gettext_lazy as _, ngettext
from django.views.generic import CreateView, DeleteView, DetailView, FormView, TemplateView, UpdateView

from AKModel.availability.models import Availability
from AKModel.metaviews import status_manager
from AKModel.metaviews.admin import AdminViewMixin, EventSlugMixin, IntermediateAdminActionView
from AKModel.metaviews.status import TemplateStatusWidget
from AKModel.models import AKCategory
from AKPreference.models import AKPreference, EventParticipant
from .forms import EventParticipantForm, PreferenceForm, PreferenceFormSet


def uuid_key(event):
    """
    Determine the session key for the participant uuid for the given event
    :param event: event to determine the session key for
    :type event: Event
    :return: session key for the participant uuid for the given event
    :rtype: str
    """
    return f"preference_user_uuid_{event.slug}"


def saved_drafts_key(event):
    """
    Determine the session key for the drafts whose preferences were just saved for the given event

    Used to let the overview page discard these drafts stored in the browser
    (see `AKPreference/js/poll_autosave.js`).
    The full draft keys (see :func:`draft_storage_key`) are stored, not only the categories, since they include
    the participant: if the session switches to another participant before the overview is shown
    (see :class:`ResumePollView`), the drafts of the new participant must not be discarded.

    :param event: event to determine the session key for
    :type event: Event
    :return: session key for the recently saved drafts for the given event
    :rtype: str
    """
    return f"preference_saved_drafts_{event.slug}"


def discard_drafts_key(event):
    """
    Determine the session key for the prefix of the drafts the browser should discard after the participant
    of the given event was deleted (see :class:`PreferencesDeletedView`)

    :param event: event to determine the session key for
    :type event: Event
    :return: session key
    :rtype: str
    """
    return f"preference_discard_drafts_{event.slug}"


def participant_marker(participant_uuid):
    """
    Determine a marker identifying the given participant without revealing their uuid

    Used in the keys of drafts stored in the browser (see :func:`draft_storage_prefix`) and in the forms of the poll
    to detect submissions of forms that were shown for another participant than the one now in the session
    (see :class:`CheckSessionForParticipantMixin`). The uuid itself grants access to the participant
    and must therefore not be stored in plain text in the browser.

    :param participant_uuid: uuid of the participant
    :type participant_uuid: uuid.UUID | str
    :return: marker (hex string)
    :rtype: str
    """
    return hashlib.sha256(str(participant_uuid).encode()).hexdigest()[:32]


def draft_storage_prefix(event, participant_uuid):
    """
    Determine the prefix of the keys under which the browser stores unsaved preferences
    of the given participant for the given event (see :func:`draft_storage_key`)

    The keys are separated by colons, which cannot be part of event slugs, so the prefix of one event or participant
    never matches the keys of another one. The participant is included as a hash of their uuid: drafts of different
    people using the same browser must not be mixed up, but the uuid itself grants access to the participant
    and must therefore not be stored in plain text in the browser.

    :param event: event the preferences belong to
    :type event: Event
    :param participant_uuid: uuid of the participant the preferences belong to
    :type participant_uuid: uuid.UUID | str
    :return: storage key prefix
    :rtype: str
    """
    return f"akplanning_poll_draft:{event.slug}:{participant_marker(participant_uuid)}:"


def draft_storage_key(event, participant_uuid, category):
    """
    Determine the key under which the browser stores unsaved preferences of the given participant
    for the given event and category (see `AKPreference/js/poll_autosave.js`)

    If the session gets lost, the participant can restore their unsaved choices in the same browser
    by continuing with their personal link (see :class:`ResumePollView`)

    :param event: event the preferences belong to
    :type event: Event
    :param participant_uuid: uuid of the participant the preferences belong to
    :type participant_uuid: uuid.UUID | str
    :param category: category the preferences belong to
    :type category: AKCategory | int
    :return: storage key
    :rtype: str
    """
    category_pk = category if isinstance(category, int) else category.pk
    return f"{draft_storage_prefix(event, participant_uuid)}{category_pk}"


def absolute_url(request, path):
    """
    Build an absolute URL for the given path to show to users

    Uses the configured ``BASE_URL`` if set, since the scheme and host of the request may be wrong
    behind a reverse proxy (e.g., http instead of https or an internal host name).
    Otherwise, falls back to the scheme and host of the request.

    :param request: current request
    :type request: HttpRequest
    :param path: absolute path (as returned by ``reverse``), including the script prefix
    :type path: str
    :return: absolute URL
    :rtype: str
    """
    base_url = getattr(settings, "BASE_URL", None)
    # Invalid values are reported by the system check (see AKPreference.checks.check_base_url)
    if base_url and isinstance(base_url, str):
        return f"{base_url.rstrip('/')}{path}"
    return request.build_absolute_uri(path)


class PreferencePollCreateView(EventSlugMixin, SuccessMessageMixin, FormView):
    """
    View: Show a form to register the AK preference of a participant.

    The form creates the `EventParticipant` instance as well as the
    AKPreferences for each AK of the event.

    For the creation of the event participant, a `EventParticipantForm` is used.
    For the preferences, a ModelFormset is created.
    """


class EventSlugRedirectWhenInactiveMixin(EventSlugMixin):
    """
    Mixin to redirect to the dashboard when the event is not active
    """

    def dispatch(self, request, *args, **kwargs):
        self._load_event()
        if not self.event.active or (self.event.poll_hidden and not request.user.is_staff):
            messages.warning(request, _("Preference poll is not active"))
            return redirect(reverse_lazy("dashboard:dashboard_event", kwargs={"slug": self.event.slug}))
        return super().dispatch(request, *args, **kwargs)


class PreferencePollStartView(EventSlugRedirectWhenInactiveMixin, CreateView):
    """
    View: Start the preference poll for the event by showing the preference poll create form

    This view is used to start the preference poll for the event by showing the preference poll create form.
    """
    model = EventParticipant
    template_name = "AKPreference/poll_start.html"
    title = _("Start Preference Poll")
    form_class = EventParticipantForm

    def get_success_url(self):
        return reverse_lazy("poll:overview", kwargs={"event_slug": self.event.slug})

    def get(self, request, *args, **kwargs):
        # Check whether the user already registered for preference polling for this event and
        # redirect to second step in that case
        key = uuid_key(self.event)
        if key in request.session:
            if self.event.eventparticipant_set.filter(uuid=request.session[key]).exists():
                return redirect(self.get_success_url())
            # If the uuid in the session is not valid anymore (e.g. because the participant was deleted),
            # remove it from the session
            del request.session[uuid_key(self.event)]
            messages.warning(request,
                             _("There was an error discovering your previously entered information. "
                               "Please start again."))
        return super().get(request, *args, **kwargs)

    def form_valid(self, form):
        s = super().form_valid(form)
        # Save the uuid of the created participant in the session to recognize the user in the next step
        self.request.session[uuid_key(self.event)] = str(self.object.uuid)
        return s

    def get_initial(self):
        # Load initial values for the form
        # Used to directly add the first owner and the event this AK will belong to
        initials = super().get_initial()
        initials['event'] = self.event
        return initials


class CheckSessionForParticipantMixin:
    """
    Mixin to check whether the session contains a valid participant uuid for the event
    and redirect to the start page if not

    The check is done for all request methods: The session may expire or the participant may be deleted
    while a form is open, so submitted forms have to be checked as well.
    Requires the event to be loaded before (e.g., by :class:`EventSlugRedirectWhenInactiveMixin`).

    The session may also switch to another participant while a form is open (e.g., by opening a personal link
    in another tab, see :class:`ResumePollView`). Forms therefore have to include the marker of the participant
    they were shown for (``participant_marker`` in the context, as hidden field of the same name),
    and submissions for another participant than the one in the session are rejected.
    """
    participant_marker_field = "participant_marker"

    def dispatch(self, request, *args, **kwargs):
        """
        Override dispatch method of view
        """
        start_url = reverse_lazy("poll:start", kwargs={"event_slug": self.event.slug})
        key = uuid_key(self.event)
        if key not in request.session:
            if request.method == "POST":
                messages.warning(request,
                                 _("Your session has expired, so your input could not be saved. "
                                   "Please start again."))
            return redirect(start_url)
        if not self.event.eventparticipant_set.filter(uuid=request.session[key]).exists():
            # If the uuid in the session is not valid anymore (e.g. because the participant was deleted),
            # remove it from the session
            del request.session[key]
            messages.warning(request,
                             _("There was an error discovering your previously entered information. "
                               "Please start again."))
            return redirect(start_url)
        if (request.method not in ("GET", "HEAD", "OPTIONS")
                and request.POST.get(self.participant_marker_field) != participant_marker(request.session[key])):
            # The form was shown for another participant (or is incomplete): do not change the participant
            # now in the session. Drafts stored in the browser are kept, since nothing was saved
            messages.warning(request,
                             _("In the meantime, this browser switched to other information (e.g., by opening "
                               "a personal link in another tab). Your input was not saved, please check it again."))
            return redirect(reverse_lazy("poll:overview", kwargs={"event_slug": self.event.slug}))
        return super().dispatch(request, *args, **kwargs)

    def get_context_data(self, **kwargs):
        """
        Add the marker of the participant in the session, to be included in forms
        """
        context = super().get_context_data(**kwargs)
        context["participant_marker"] = participant_marker(self.request.session[uuid_key(self.event)])
        return context

    def get_success_url(self):
        """
        Override get_success_url of view
        """
        return reverse_lazy("poll:overview", kwargs={"event_slug": self.event.slug})


class PreferencePollOverview(EventSlugRedirectWhenInactiveMixin, CheckSessionForParticipantMixin, TemplateView):
    """
    View: Show an overview of the preference poll for the event

    This view is used to show an overview of the preference poll for the event, including the number of participants
    and preferences registered so far.
    """
    template_name = "AKPreference/poll_overview.html"
    title = _("Preference Poll Overview")

    def get_context_data(self, *, object_list=None, **kwargs):
        context = super().get_context_data(object_list=object_list, **kwargs)
        context['uuid'] = self.request.session.get(uuid_key(self.event), None)
        context['participant'] = self.event.eventparticipant_set.get(uuid=context['uuid'])
        context['resume_url'] = absolute_url(
                self.request,
                reverse("poll:resume", kwargs={"event_slug": self.event.slug, "participant_uuid": context['uuid']})
        )
        # Preferences of these drafts were just saved, so the drafts stored in the browser can be discarded
        context['saved_draft_keys'] = self.request.session.pop(saved_drafts_key(self.event), [])
        context['categories'] = self.event.akcategory_set.all().annotate(
                has_saved_preferences=Exists(
                        AKPreference.objects.filter(
                                ak__category=OuterRef('pk'),
                                ak__trashed_at__isnull=True,
                                participant=context['participant']
                        ).exclude(AKPreference.for_owned_ak())
                )
        )
        return context


class ParticipantUpdateView(EventSlugRedirectWhenInactiveMixin, CheckSessionForParticipantMixin, UpdateView):
    """
    View: Update the participant information for the preference poll
    """
    model = EventParticipant
    template_name = "AKPreference/poll_start.html"
    title = _("Update information")
    form_class = EventParticipantForm

    def form_valid(self, form):
        r = super().form_valid(form)
        messages.success(self.request, _("Information updated."))
        return r

    def get_object(self, queryset=...):
        return EventParticipant.objects.get(uuid=self.request.session[uuid_key(self.event)])


class DeleteInformationAndPreferencesView(EventSlugRedirectWhenInactiveMixin,
                                          CheckSessionForParticipantMixin, DeleteView):
    """
    View: Delete the participant information and preferences for the preference poll
    """
    model = EventParticipant
    template_name = "AKPreference/poll_delete.html"
    title = _("Delete information and preferences")

    def get_success_url(self):
        # After deleting the participant, also remove the uuid from the session to allow re-entering the poll
        key = uuid_key(self.event)
        if key in self.request.session:
            del self.request.session[key]
        return reverse_lazy("poll:deleted", kwargs={"event_slug": self.event.slug})

    def form_valid(self, form):
        # Since Django 4.0, DeleteView deletes in form_valid (delete() is only called for DELETE requests)
        participant_uuid = self.object.uuid
        response = super().form_valid(form)
        # Only now that the deletion succeeded, let the next page discard the drafts stored in the browser
        # The confirmation is shown by the next page (see PreferencesDeletedView), so no message is added here
        self.request.session[discard_drafts_key(self.event)] = draft_storage_prefix(self.event, participant_uuid)
        return response

    def get_object(self, queryset=...):
        return EventParticipant.objects.get(uuid=self.request.session[uuid_key(self.event)])


class EnterPreferencesView(EventSlugRedirectWhenInactiveMixin, CheckSessionForParticipantMixin, FormView):
    """
    View to enter and update preferences for a given category
    """
    template_name = 'AKPreference/poll_preferences.html'
    model = EventParticipant
    ak_category = None
    object = None

    def dispatch(self, request, *args, **kwargs):
        self.ak_category = get_object_or_404(AKCategory, pk=self.kwargs['category_pk'])
        return super().dispatch(request, *args, **kwargs)

    def get_form_kwargs(self):
        kwargs = super().get_form_kwargs()
        kwargs['participant'] = self.get_object()
        kwargs['category'] = self.ak_category
        return kwargs

    def get_form_class(self):
        existing_preferences_ak_ids = self.get_object().akpreference_set.values_list('ak', flat=True)
        # AKs owned by the participant cannot be rated (see PreferenceFormSet)
        aks_without_preferences = (self.ak_category.ak_set.exclude(pk__in=existing_preferences_ak_ids)
                                   .exclude(pk__in=self.get_object().owned_aks)
                                   .prefetch_related('owners'))
        self.initial = [{'ak': ak} for ak in aks_without_preferences]

        return forms.modelformset_factory(AKPreference, form=PreferenceForm, formset=PreferenceFormSet,
                                          extra=len(self.initial))

    def get_object(self, queryset=...):  # pylint: disable=unused-argument
        """
        Override
        """
        if self.object is None:
            self.object = EventParticipant.objects.get(uuid=self.request.session[uuid_key(self.event)])
        return self.object

    def get_context_data(self, *, object_list=None, **kwargs):
        context = super().get_context_data(object_list=object_list, **kwargs)
        context['category'] = self.ak_category
        context['draft_storage_key'] = draft_storage_key(self.event, self.get_object().uuid, self.ak_category)
        context['owned_aks'] = (self.ak_category.ak_set.filter(pk__in=self.get_object().owned_aks)
                                .prefetch_related('owners'))
        ak_details = {ak.pk: ak for ak in self.ak_category.ak_set.prefetch_related('owners').all()}
        for f in context['form']:
            # Rows for AKs that are no longer available are not displayed
            if f.stale:
                continue
            # Use the (submitted or initial) value of the form instead of the initial data
            # since the latter may not match the submitted rows anymore if AKs were trashed in the meantime
            ak = ak_details[int(f["ak"].value())]
            f.fields["preference"].label = ak.name
            f.fields["preference"].help_text = (
                    _("Description: ") + ak.description
            )
            # Also update the bound field: When the form is re-displayed after validation errors,
            # the bound field was already created (and cached) during validation using the old label
            bound_field = f["preference"]
            bound_field.label = f.fields["preference"].label
            bound_field.help_text = f.fields["preference"].help_text
            f.ak_obj = ak
        return context

    def _warn_about_stale_forms(self, form):
        if form.has_stale_forms:
            messages.warning(self.request, _("Some AKs were removed in the meantime. "
                                             "Your preferences for them were not saved."))
        if form.has_owned_stale_forms:
            messages.warning(self.request, _("You are responsible for some AKs by now. "
                                             "Your preferences for them were not saved."))

    def form_invalid(self, form):
        self._warn_about_stale_forms(form)
        return super().form_invalid(form)

    def form_valid(self, form):
        self._warn_about_stale_forms(form)
        count_saved = 0
        count_deleted = 0

        # Loop over all forms in the formset and store all preferences that are not "ignore"
        # Delete previously saved preferences that are now set to "ignore"
        for f in form.forms:
            if "preference" in f.cleaned_data:
                o = f.save(commit=False)
                if f.cleaned_data['preference'] > 0:
                    o.save()
                    count_saved += 1
                # Rows may also be validated if they were not saved before (e.g., if AKs were trashed in the meantime)
                elif o.pk is not None:
                    o.delete()
                    count_deleted += 1

        # Let the overview page discard the draft of this category stored in the browser
        key = saved_drafts_key(self.event)
        draft_key = draft_storage_key(self.event, self.get_object().uuid, self.ak_category)
        self.request.session[key] = sorted(set(self.request.session.get(key, [])) | {draft_key})

        messages.success(
                self.request,
                ngettext("%(count)d preference saved/updated.", "%(count)d preferences saved/updated.",
                         count_saved) % {"count": count_saved}
                + " "
                + ngettext("%(count)d previously saved preference deleted.",
                           "%(count)d previously saved preferences deleted.",
                           count_deleted) % {"count": count_deleted}
        )
        return redirect(self.get_success_url())


class PreferencesDeletedView(EventSlugRedirectWhenInactiveMixin, TemplateView):
    """
    View: Confirm that the participant information and preferences were deleted

    Also discards the unsaved preferences of the deleted participant stored in the browser.
    This is done here and not when submitting the deletion, so the drafts are kept if the deletion fails.
    """
    template_name = "AKPreference/poll_deleted.html"
    # Only shown, never submitted (EventSlugMixin would otherwise forward POST to a non-existent handler)
    http_method_names = ["get", "head", "options"]

    def get(self, request, *args, **kwargs):
        prefix = request.session.pop(discard_drafts_key(self.event), None)
        if prefix is None:
            # Only shown directly after deleting
            return redirect(reverse_lazy("dashboard:dashboard_event", kwargs={"slug": self.event.slug}))
        return self.render_to_response(self.get_context_data(draft_storage_prefix=prefix, **kwargs))


class ResumePollView(EventSlugRedirectWhenInactiveMixin, TemplateView):
    """
    View: Continue the preference poll as an existing participant using their personal link

    The link contains the non-guessable uuid of the participant. Confirming stores the uuid in the session,
    e.g., to continue on another device or after the session expired.

    The participant is only stored on POST after an explicit confirmation: Otherwise, anyone could send a link
    that silently makes the session of the victim use another participant, and the victim would then enter their
    information and preferences into a record the sender of the link can read.
    """
    template_name = "AKPreference/poll_resume.html"
    participant = None

    def _load_participant(self):
        self.participant = self.event.eventparticipant_set.filter(uuid=self.kwargs["participant_uuid"]).first()
        return self.participant

    def _invalid_link(self):
        messages.warning(self.request, _("This link is not valid (anymore). Please start again."))
        return redirect(reverse_lazy("poll:start", kwargs={"event_slug": self.event.slug}))

    def get(self, request, *args, **kwargs):
        if self._load_participant() is None:
            return self._invalid_link()
        if request.session.get(uuid_key(self.event)) == str(self.participant.uuid):
            # Already continuing as this participant, nothing to confirm
            return redirect(reverse_lazy("poll:overview", kwargs={"event_slug": self.event.slug}))
        return super().get(request, *args, **kwargs)

    def get_context_data(self, **kwargs):
        context = super().get_context_data(**kwargs)
        context["participant"] = self.participant
        context["replaces_other_participant"] = self._has_other_participant_in_session()
        return context

    def _has_other_participant_in_session(self):
        """
        Whether the session contains another (still existing) participant, which will be replaced when confirming

        A uuid of a participant that no longer exists is removed from the session instead
        """
        key = uuid_key(self.event)
        if key not in self.request.session:
            return False
        if self.event.eventparticipant_set.filter(uuid=self.request.session[key]).exists():
            return True
        del self.request.session[key]
        return False

    def post(self, request, *args, **kwargs):
        if self._load_participant() is None:
            return self._invalid_link()
        # Use a new session key when switching to another participant (protection against session fixation)
        request.session.cycle_key()
        request.session[uuid_key(self.event)] = str(self.participant.uuid)
        messages.success(request, _("Welcome back! You can continue entering your preferences."))
        return redirect(reverse_lazy("poll:overview", kwargs={"event_slug": self.event.slug}))


@status_manager.register(name="preferences")
class PreferenceOverviewWidget(TemplateStatusWidget):
    """
    Status page widget: Preferences
    """
    required_context_type = "event"
    title = _("Preference Poll Summary")
    template_name = "admin/AKPreference/status/preference_overview.html"

    def get_context_data(self, context) -> dict:
        context = super().get_context_data(context)
        context["participants_count"] = context["event"].eventparticipant_set.count()
        context["preference_count"] = context["event"].akpreference_set.count()
        return context


class AnonymizeParticipantsView(IntermediateAdminActionView):
    """
    View: Confirmation page to anonymize all given participants by removing their name and institution

    Confirmation functionality provided by :class:`AKModel.metaviews.admin.IntermediateAdminView`
    """
    title = _("Anonymize participants")
    model = EventParticipant
    confirmation_message = _("The following participants will be anonymized by removing their name and institution. "
                             "This cannot be undone!")
    success_message = _("Participants successfully anonymized.")

    def action(self, form):
        self.entities.update(name='', institution='')


class ParticipantAdminView(AdminViewMixin, DetailView):
    """
    View: Get information about a participant (preferences and availabilities)
    """
    model = EventParticipant
    context_object_name = 'participant'
    template_name = "admin/AKPreference/participant.html"
    # Colors to highlight the preference levels (indexed by preference level)
    PREFERENCE_COLORS = ['#555', '#75caeb', '#158cba', '#ff4136']

    def get_context_data(self, **kwargs):
        context = super().get_context_data(**kwargs)
        context['event'] = self.object.event
        # Preferences for AKs owned by the participant are ignored (see AKPreference.for_owned_ak)
        context["preferences"] = (AKPreference.objects.filter(participant=self.object, preference__gt=0)
                                  .exclude(AKPreference.for_owned_ak())
                                  .select_related('ak')
                                  .order_by('-preference'))
        relevant_aks = context["preferences"].values_list('ak', flat=True)
        context["akslots"] = context["event"].akslot_set.select_related('ak', 'room').filter(
                ak__in=relevant_aks).annotate(
                preference=Subquery(
                        AKPreference.objects.filter(
                                participant=self.object,
                                ak=OuterRef('ak')
                        ).values('preference')[:1]
                )
        )
        context["akslots"] = list(context["akslots"])
        for akslot in context["akslots"]:
            akslot.color = self.PREFERENCE_COLORS[akslot.preference]
        context["availabilities"] = Availability.objects.filter(participant=self.object).all()
        context["title_in_cal"] = "akname"
        return context
