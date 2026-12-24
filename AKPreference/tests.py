# pylint: disable=too-many-lines
import uuid
from datetime import timedelta

from django.contrib import admin
from django.contrib.auth import get_user_model
from django.contrib.messages import get_messages
from django.core.exceptions import ValidationError
from django.test import RequestFactory, TestCase, override_settings
from django.urls import reverse

from AKModel.availability.models import Availability
from AKModel.models import AK, AKOwner, AKRequirement, Event
from AKModel.tests.test_views import BasicViewTests
from AKPreference.admin import EventParticipantAdmin
from AKPreference.checks import check_base_url
from AKPreference.forms import EventParticipantForm
from AKPreference.models import AKPreference, EventParticipant
from AKPreference.views import discard_drafts_key, draft_storage_key, draft_storage_prefix, participant_marker, \
    saved_drafts_key, uuid_key
from AKSolverInterface.lookup import lookup_participants
from AKSolverInterface.serializers import ExportEventSerializer


class PollViewTests(BasicViewTests, TestCase):
    """
    Tests for AKPreference Poll
    """
    fixtures = ['model.json']
    APP_NAME = 'poll'

    def test_poll_redirect(self):
        """
        Test: Make sure that user is redirected from poll to dashboard when poll is hidden
        """
        event = Event.objects.get(slug='kif42')
        _, url_poll = self._name_and_url(('start', {'event_slug': event.slug}))
        url_dashboard = reverse("dashboard:dashboard_event", kwargs={"slug": event.slug})

        event.poll_hidden = True
        event.save()

        self.client.logout()
        response = self.client.get(url_poll)

        self.assertRedirects(response, url_dashboard,
                             msg_prefix=f"Redirect away from poll not working ({url_poll} -> {url_dashboard})")

        self.client.force_login(self.staff_user)
        response = self.client.get(url_poll)

        self.assertEqual(
                response.status_code,
                200,
                msg=f"{url_poll} broken",
        )

        self.assertTemplateUsed(response, "AKPreference/poll_start.html",
                                msg_prefix="Poll is not visible for staff user")


class EnterPreferencesTrashedAKTests(TestCase):
    """
    Tests for entering preferences when AKs are moved to the trash
    """
    fixtures = ['model.json']

    def setUp(self):
        self.event = Event.objects.get(slug='kif42')
        self.event.poll_hidden = False
        self.event.save()
        self.participant = EventParticipant.objects.create(event=self.event, name="Participant")
        session = self.client.session
        session[uuid_key(self.event)] = str(self.participant.uuid)
        session.save()
        # Category 4 contains AKs 1 and 4
        self.url = reverse('poll:preferences-enter', kwargs={'event_slug': self.event.slug, 'category_pk': 4})

    def _post_data(self, rows, initial_forms=0):
        """
        Build the POST data of the formset, each row is a tuple (preference id or None, AK id, preference level)
        """
        data = {
            'participant_marker': participant_marker(self.participant.uuid),
            'form-TOTAL_FORMS': str(len(rows)),
            'form-INITIAL_FORMS': str(initial_forms),
            'form-MIN_NUM_FORMS': '0',
            'form-MAX_NUM_FORMS': '1000',
        }
        for i, (pref_id, ak_id, preference) in enumerate(rows):
            data.update({
                f'form-{i}-event': self.event.pk,
                f'form-{i}-participant': self.participant.pk,
                f'form-{i}-ak': ak_id,
                f'form-{i}-preference': preference,
            })
            if pref_id is not None:
                data[f'form-{i}-id'] = pref_id
        return data

    def test_saved_preference_for_trashed_ak(self):
        """
        Test: The form can still be displayed when an AK with a saved preference was trashed
        """
        AKPreference.objects.create(event=self.event, participant=self.participant, ak_id=1, preference=2)
        AK.objects.get(pk=1).move_to_trash()

        response = self.client.get(self.url)
        self.assertEqual(response.status_code, 200)
        self.assertEqual([f.ak_obj.pk for f in response.context['form']], [4])

    def test_submit_for_other_participant(self):
        """
        Test: Changing the submitted participant does not save preferences for another participant
        """
        other = EventParticipant.objects.create(event=self.event, name="Other")
        data = self._post_data([(None, 1, 2), (None, 4, 1)])
        data['form-0-participant'] = other.pk

        response = self.client.post(self.url, data)
        self.assertRedirects(response, reverse('poll:overview', kwargs={'event_slug': self.event.slug}))
        self.assertFalse(other.akpreference_set.exists())
        self.assertCountEqual(self.participant.akpreference_set.values_list('ak', 'preference'), [(1, 2), (4, 1)])

    def test_submit_existing_preference_of_other_participant(self):
        """
        Test: Submitting the id of a preference of another participant does not change it
        (the row is treated as a new preference of the participant instead)
        """
        other = EventParticipant.objects.create(event=self.event, name="Other")
        pref = AKPreference.objects.create(event=self.event, participant=other, ak_id=1, preference=1)

        response = self.client.post(self.url, self._post_data([(pref.pk, 1, 2)], initial_forms=1))
        self.assertRedirects(response, reverse('poll:overview', kwargs={'event_slug': self.event.slug}))
        pref.refresh_from_db()
        self.assertEqual((pref.participant, pref.preference), (other, 1))
        self.assertEqual(list(self.participant.akpreference_set.values_list('ak', 'preference')), [(1, 2)])

    def test_submit_after_ak_was_trashed(self):
        """
        Test: Submitting the form after an AK was trashed saves the remaining preferences
        """
        AK.objects.get(pk=1).move_to_trash()

        response = self.client.post(self.url, self._post_data([(None, 1, 2), (None, 4, 2)]))
        self.assertRedirects(response, reverse('poll:overview', kwargs={'event_slug': self.event.slug}))
        self.assertEqual(list(self.participant.akpreference_set.values_list('ak', 'preference')), [(4, 2)])
        self.assertIn("Some AKs were removed in the meantime. Your preferences for them were not saved.",
                      [str(m) for m in get_messages(response.wsgi_request)])

    def test_submit_ignore_after_ak_was_trashed(self):
        """
        Test: Submitting "ignore" for a new preference after an AK was trashed does not fail
        """
        AK.objects.get(pk=1).move_to_trash()

        response = self.client.post(self.url, self._post_data([(None, 1, 2), (None, 4, 0)]))
        self.assertRedirects(response, reverse('poll:overview', kwargs={'event_slug': self.event.slug}))
        self.assertFalse(self.participant.akpreference_set.exists())

    def test_invalid_submit_after_ak_was_trashed(self):
        """
        Test: An invalid submission after an AK with a saved preference was trashed is displayed again
        with the correct AKs
        """
        pref = AKPreference.objects.create(event=self.event, participant=self.participant, ak_id=1, preference=2)
        AK.objects.get(pk=1).move_to_trash()

        response = self.client.post(self.url, self._post_data([(pref.pk, 1, 2), (None, 4, 99)], initial_forms=1))
        self.assertEqual(response.status_code, 200)
        forms = [f for f in response.context['form'] if not f.stale]
        self.assertEqual([f.ak_obj.pk for f in forms], [4])
        self.assertIn('preference', forms[0].errors)
        self.assertEqual(AKPreference.objects.get(pk=pref.pk).preference, 2)

    def test_resubmit_after_invalid_submit_with_trashed_ak(self):
        """
        Test: Resubmitting a form that was re-displayed without the rows of trashed AKs
        saves the preferences and does not warn about the removed AKs again
        """
        AK.objects.get(pk=1).move_to_trash()
        self.client.post(self.url, self._post_data([(None, 1, 2), (None, 4, 99)]))

        # The row for the trashed AK is not rendered again, but still counted in the management form
        data = self._post_data([(None, 1, 2), (None, 4, 2)])
        data = {k: v for k, v in data.items() if not k.startswith('form-0-')}
        response = self.client.post(self.url, data)
        self.assertRedirects(response, reverse('poll:overview', kwargs={'event_slug': self.event.slug}))
        self.assertEqual(list(self.participant.akpreference_set.values_list('ak', 'preference')), [(4, 2)])
        self.assertNotIn("Some AKs were removed in the meantime. Your preferences for them were not saved.",
                         [str(m) for m in get_messages(response.wsgi_request)])


class ParticipantAKOwnerTests(TestCase):
    """
    Tests for linking participants to AK owners
    """
    fixtures = ['model.json']

    def setUp(self):
        self.event = Event.objects.get(slug='kif42')

    def test_form_ak_owner_optional_and_restricted_to_event(self):
        """
        Test: The AK owner field is optional and only offers the AK owners of the event
        """
        form = EventParticipantForm(initial={'event': self.event})
        self.assertFalse(form.fields['ak_owner'].required)
        self.assertCountEqual(form.fields['ak_owner'].queryset, AKOwner.objects.filter(event=self.event))

    def test_form_without_ak_owners(self):
        """
        Test: The AK owner field is not shown if the event has no AK owners
        """
        AKOwner.objects.filter(event=self.event).delete()
        form = EventParticipantForm(initial={'event': self.event})
        self.assertNotIn('ak_owner', form.fields)

    def test_export_linked_owner(self):
        """
        Test: A participant linked to an AK owner is required for all slots of the AKs of that owner
        (replacing their own preferences for these AKs) and no dummy participant is exported for that owner
        """
        owner = AKOwner.objects.get(pk=1)  # owns AKs 1 and 4
        participant = EventParticipant.objects.create(event=self.event, name="Owner", ak_owner=owner)
        requirement = AKRequirement.objects.filter(event=self.event).first()
        participant.requirements.add(requirement)
        AKPreference.objects.create(event=self.event, participant=participant, ak_id=1, preference=2)
        AKPreference.objects.create(event=self.event, participant=participant, ak_id=2, preference=1)

        export = ExportEventSerializer(self.event).data
        exported = next(p for p in export['participants'] if p['id'] == participant.pk)
        expected = [{'ak_id': 2, 'required': False, 'preference_score': 1}] + [
            {'ak_id': slot_pk, 'required': True, 'preference_score': -1} for slot_pk in [1, 5, 6, 7, 8]
        ]
        self.assertCountEqual(exported['preferences'], expected)
        self.assertEqual(exported['time_constraints'], [])
        # room constraints are kept, e.g. for accessibility needs
        self.assertEqual(exported['room_constraints'], [requirement.name])

        dummy_names = [p['info']['name'] for p in export['participants'] if p['id'] != participant.pk]
        self.assertNotIn(f"{owner} [AKOwner]", dummy_names)
        self.assertIn(f"{AKOwner.objects.get(pk=2)} [AKOwner]", dummy_names)

    def test_ak_owner_must_belong_to_event(self):
        """
        Test: A participant cannot be linked to an AK owner of another event
        """
        other_owner = AKOwner.objects.exclude(event=self.event).first()
        participant = EventParticipant(event=self.event, name="Owner", ak_owner=other_owner)
        with self.assertRaises(ValidationError) as context:
            participant.full_clean()
        self.assertIn('ak_owner', context.exception.message_dict)

        participant.ak_owner = AKOwner.objects.get(pk=1)
        participant.full_clean()

    def test_poll_owned_aks_not_rated(self):
        """
        Test: AKs owned by a linked participant are shown as their own AKs in the poll and cannot be rated
        """
        self.event.poll_hidden = False
        self.event.save()
        participant = EventParticipant.objects.create(event=self.event, name="Owner",
                                                      ak_owner=AKOwner.objects.get(pk=1))
        session = self.client.session
        session[uuid_key(self.event)] = str(participant.uuid)
        session.save()
        # Category 4 contains AKs 1 and 4, both owned by AK owner 1
        url = reverse('poll:preferences-enter', kwargs={'event_slug': self.event.slug, 'category_pk': 4})

        response = self.client.get(url)
        self.assertEqual(response.status_code, 200)
        self.assertEqual(len(response.context['form'].forms), 0)
        self.assertCountEqual([ak.pk for ak in response.context['owned_aks']], [1, 4])
        self.assertContains(response, "Your AK")

        # Submitted preferences for owned AKs are not saved
        response = self.client.post(url, {
            'participant_marker': participant_marker(participant.uuid),
            'form-TOTAL_FORMS': '1', 'form-INITIAL_FORMS': '0', 'form-MIN_NUM_FORMS': '0',
            'form-MAX_NUM_FORMS': '1000', 'form-0-event': self.event.pk, 'form-0-participant': participant.pk,
            'form-0-ak': 1, 'form-0-preference': 2,
        })
        self.assertRedirects(response, reverse('poll:overview', kwargs={'event_slug': self.event.slug}))
        self.assertFalse(participant.akpreference_set.exists())
        # The AK was not removed, the participant is responsible for it (e.g., linked in another tab)
        messages = [str(m) for m in get_messages(response.wsgi_request)]
        self.assertIn("You are responsible for some AKs by now. Your preferences for them were not saved.", messages)
        self.assertNotIn("Some AKs were removed in the meantime. Your preferences for them were not saved.", messages)

    def test_preferences_for_owned_aks_not_counted(self):
        """
        Test: Preferences saved before linking the participant to the owner of the AK are kept,
        but neither counted in the poll overview, the admin, nor the lookup
        """
        self.event.poll_hidden = False
        self.event.save()
        participant = EventParticipant.objects.create(event=self.event, name="Owner")
        # Category 4 contains AKs 1 and 4, both owned by AK owner 1
        AKPreference.objects.create(event=self.event, participant=participant, ak_id=1, preference=2)
        participant.ak_owner = AKOwner.objects.get(pk=1)
        participant.save()
        session = self.client.session
        session[uuid_key(self.event)] = str(participant.uuid)
        session.save()

        response = self.client.get(reverse('poll:overview', kwargs={'event_slug': self.event.slug}))
        category = next(c for c in response.context['categories'] if c.pk == 4)
        self.assertFalse(category.has_saved_preferences)

        model_admin = EventParticipantAdmin(EventParticipant, admin.site)
        self.assertEqual(model_admin.get_queryset(RequestFactory().get('/')).get(pk=participant.pk).preference_count,
                         0)
        self.assertIn(['Preferences', '0'], lookup_participants(self.event)[str(participant.pk)]['fields'])
        self.assertTrue(participant.akpreference_set.exists())

    def test_dummy_ids_match_lookup_without_preferences(self):
        """
        Test: Without exporting preferences, a dummy participant is exported for a linked owner,
        and its id can be resolved by the lookup
        """
        owner = AKOwner.objects.get(pk=1)
        EventParticipant.objects.create(event=self.event, name="Owner", ak_owner=owner)

        export = ExportEventSerializer(self.event, export_preferences=False).data
        lookup = lookup_participants(self.event)
        dummy = next(p for p in export['participants'] if p['info']['name'] == f"{owner} [AKOwner]")
        self.assertIn(str(dummy['id']), lookup)
        self.assertIn(str(owner), str(lookup[str(dummy['id'])]['title']))
        for participant in export['participants']:
            self.assertIn(str(participant['id']), lookup)


class RequiredPreferenceTests(TestCase):
    """
    Tests for the preference level 'Required', which can no longer be selected but is kept for existing preferences
    """
    fixtures = ['model.json']

    def setUp(self):
        self.event = Event.objects.get(slug='kif42')
        self.event.poll_hidden = False
        self.event.save()
        self.participant = EventParticipant.objects.create(event=self.event, name="Participant")
        session = self.client.session
        session[uuid_key(self.event)] = str(self.participant.uuid)
        session.save()
        # Category 4 contains AKs 1 and 4
        self.url = reverse('poll:preferences-enter', kwargs={'event_slug': self.event.slug, 'category_pk': 4})

    def _post(self, rows, initial_forms=0):
        """
        Submit the formset, each row is a tuple (preference id or None, AK id, preference level)
        """
        data = {
            'participant_marker': participant_marker(self.participant.uuid),
            'form-TOTAL_FORMS': str(len(rows)),
            'form-INITIAL_FORMS': str(initial_forms),
            'form-MIN_NUM_FORMS': '0',
            'form-MAX_NUM_FORMS': '1000',
        }
        for i, (pref_id, ak_id, preference) in enumerate(rows):
            data.update({
                f'form-{i}-event': self.event.pk,
                f'form-{i}-participant': self.participant.pk,
                f'form-{i}-ak': ak_id,
                f'form-{i}-preference': preference,
            })
            if pref_id is not None:
                data[f'form-{i}-id'] = pref_id
        return self.client.post(self.url, data)

    @staticmethod
    def _choices(form) -> list[int]:
        return [value for value, _label in form.fields['preference'].choices]

    def test_required_only_offered_for_existing_required_preferences(self):
        """
        Test: 'Required' is only offered for rows whose saved preference already is 'Required'
        """
        AKPreference.objects.create(event=self.event, participant=self.participant, ak_id=1,
                                    preference=AKPreference.PreferenceLevel.REQUIRED)

        response = self.client.get(self.url)
        choices = {f.ak_obj.pk: self._choices(f) for f in response.context['form']}
        self.assertIn(AKPreference.PreferenceLevel.REQUIRED, choices[1])
        self.assertNotIn(AKPreference.PreferenceLevel.REQUIRED, choices[4])

    def test_existing_required_preference_kept(self):
        """
        Test: Saving the preferences again keeps an existing 'Required' preference
        """
        pref = AKPreference.objects.create(event=self.event, participant=self.participant, ak_id=1,
                                           preference=AKPreference.PreferenceLevel.REQUIRED)

        response = self._post([(pref.pk, 1, 3), (None, 4, 1)], initial_forms=1)
        self.assertRedirects(response, reverse('poll:overview', kwargs={'event_slug': self.event.slug}))
        pref.refresh_from_db()
        self.assertEqual(pref.preference, AKPreference.PreferenceLevel.REQUIRED)

    def test_required_cannot_be_selected(self):
        """
        Test: 'Required' cannot be selected for new preferences or preferences with another level
        """
        pref = AKPreference.objects.create(event=self.event, participant=self.participant, ak_id=1, preference=2)

        response = self._post([(pref.pk, 1, 3), (None, 4, 3)], initial_forms=1)
        self.assertEqual(response.status_code, 200)
        self.assertTrue(all('preference' in f.errors for f in response.context['form']))
        pref.refresh_from_db()
        self.assertEqual(pref.preference, 2)
        self.assertFalse(self.participant.akpreference_set.filter(ak_id=4).exists())

    def test_export_required_preference(self):
        """
        Test: Existing 'Required' preferences are exported as hard constraints,
        including the availabilities of the participant
        """
        AKPreference.objects.create(event=self.event, participant=self.participant, ak_id=1,
                                    preference=AKPreference.PreferenceLevel.REQUIRED)
        Availability.objects.create(event=self.event, participant=self.participant, start=self.event.start,
                                    end=self.event.start + timedelta(days=1))

        export = ExportEventSerializer(self.event).data
        exported = next(p for p in export['participants'] if p['id'] == self.participant.pk)
        self.assertCountEqual(exported['preferences'], [
            {'ak_id': slot_pk, 'required': True, 'preference_score': -1}
            for slot_pk in AK.objects.get(pk=1).akslot_set.values_list('pk', flat=True)
        ])
        constraint = f"availability-participant-{self.participant.pk}"
        self.assertEqual(exported['time_constraints'], [constraint])
        self.assertTrue(any(constraint in timeslot['fulfilled_time_constraints']
                            for block in export['timeslots']['blocks'] for timeslot in block))


class MissingSessionTests(TestCase):
    """
    Tests for requests to the poll views without a valid participant in the session
    (e.g., because the session expired or the participant was deleted while the form was open)
    """
    fixtures = ['model.json']

    def setUp(self):
        self.event = Event.objects.get(slug='kif42')
        self.event.poll_hidden = False
        self.event.save()
        self.participant = EventParticipant.objects.create(event=self.event, name="Participant")
        self.start_url = reverse('poll:start', kwargs={'event_slug': self.event.slug})
        # Category 4 contains AKs 1 and 4
        self.preferences_url = reverse('poll:preferences-enter',
                                       kwargs={'event_slug': self.event.slug, 'category_pk': 4})
        self.preference_data = {
            'form-TOTAL_FORMS': '1',
            'form-INITIAL_FORMS': '0',
            'form-MIN_NUM_FORMS': '0',
            'form-MAX_NUM_FORMS': '1000',
            'form-0-ak': 1,
            'form-0-preference': 2,
        }

    def _set_session_uuid(self, value):
        session = self.client.session
        session[uuid_key(self.event)] = value
        session.save()

    def _assert_warning(self, response):
        warnings = [m for m in get_messages(response.wsgi_request) if m.level_tag == 'warning']
        self.assertEqual(len(warnings), 1)

    def test_submit_preferences_without_session(self):
        """
        Test: Submitting preferences without a participant in the session redirects to the start page
        """
        response = self.client.post(self.preferences_url, self.preference_data)
        self.assertRedirects(response, self.start_url)
        self._assert_warning(response)
        self.assertFalse(AKPreference.objects.filter(event=self.event).exists())

    def test_submit_preferences_for_deleted_participant(self):
        """
        Test: Submitting preferences for a participant that no longer exists redirects to the start page
        and removes the invalid uuid from the session
        """
        self._set_session_uuid(str(self.participant.uuid))
        self.participant.delete()
        response = self.client.post(self.preferences_url, self.preference_data)
        self.assertRedirects(response, self.start_url)
        self._assert_warning(response)
        self.assertNotIn(uuid_key(self.event), self.client.session)
        self.assertFalse(AKPreference.objects.filter(event=self.event).exists())

    def test_show_pages_for_deleted_participant(self):
        """
        Test: Showing the poll pages for a participant that no longer exists redirects to the start page
        """
        for url_name, kwargs in [('poll:overview', {}), ('poll:participant-update', {}),
                                 ('poll:participant-delete', {}), ('poll:preferences-enter', {'category_pk': 4})]:
            with self.subTest(url_name=url_name):
                self._set_session_uuid(str(self.participant.uuid))
                EventParticipant.objects.filter(pk=self.participant.pk).delete()
                response = self.client.get(reverse(url_name, kwargs={'event_slug': self.event.slug, **kwargs}))
                self.assertRedirects(response, self.start_url)
                self.assertNotIn(uuid_key(self.event), self.client.session)

    def test_update_and_delete_without_session(self):
        """
        Test: Updating or deleting the participant information without a session redirects to the start page
        """
        for url_name in ['poll:participant-update', 'poll:participant-delete']:
            with self.subTest(url_name=url_name):
                response = self.client.post(reverse(url_name, kwargs={'event_slug': self.event.slug}), {})
                self.assertRedirects(response, self.start_url)
        self.assertTrue(EventParticipant.objects.filter(pk=self.participant.pk).exists())


class ResumePollTests(TestCase):
    """
    Tests for continuing the preference poll using the personal link of a participant
    """
    fixtures = ['model.json']

    def setUp(self):
        self.event = Event.objects.get(slug='kif42')
        self.event.poll_hidden = False
        self.event.save()
        self.participant = EventParticipant.objects.create(event=self.event, name="Participant")
        self.overview_url = reverse('poll:overview', kwargs={'event_slug': self.event.slug})
        self.start_url = reverse('poll:start', kwargs={'event_slug': self.event.slug})

    def _resume_url(self, participant_uuid, event=None):
        return reverse('poll:resume', kwargs={'event_slug': (event or self.event).slug,
                                              'participant_uuid': participant_uuid})

    def _set_session_participant(self, participant):
        session = self.client.session
        session[uuid_key(self.event)] = str(participant.uuid)
        session.save()

    def test_resume_asks_for_confirmation(self):
        """
        Test: Opening the personal link only shows a confirmation page and does not change the session
        """
        response = self.client.get(self._resume_url(self.participant.uuid))
        self.assertEqual(response.status_code, 200)
        self.assertTemplateUsed(response, 'AKPreference/poll_resume.html')
        self.assertContains(response, self.participant.name)
        self.assertFalse(response.context['replaces_other_participant'])
        self.assertNotIn(uuid_key(self.event), self.client.session)

    def test_resume(self):
        """
        Test: Confirming stores the participant in a new session key and shows the overview
        """
        self.client.get(self.start_url)
        old_session_key = self.client.session.session_key
        response = self.client.post(self._resume_url(self.participant.uuid))
        self.assertRedirects(response, self.overview_url)
        self.assertEqual(self.client.session[uuid_key(self.event)], str(self.participant.uuid))
        self.assertNotEqual(self.client.session.session_key, old_session_key)
        self.assertEqual(self.client.get(self.overview_url).context['participant'], self.participant)

    def test_resume_does_not_replace_other_participant_without_confirmation(self):
        """
        Test: Opening the personal link does not silently replace another participant stored in the session
        """
        other = EventParticipant.objects.create(event=self.event, name="Other")
        self._set_session_participant(other)
        response = self.client.get(self._resume_url(self.participant.uuid))
        self.assertEqual(response.status_code, 200)
        self.assertTrue(response.context['replaces_other_participant'])
        self.assertEqual(self.client.session[uuid_key(self.event)], str(other.uuid))

    def test_resume_with_deleted_participant_in_session(self):
        """
        Test: A participant in the session that no longer exists is not reported as being replaced,
        and removed from the session
        """
        other = EventParticipant.objects.create(event=self.event, name="Other")
        self._set_session_participant(other)
        other.delete()
        response = self.client.get(self._resume_url(self.participant.uuid))
        self.assertEqual(response.status_code, 200)
        self.assertFalse(response.context['replaces_other_participant'])
        self.assertNotContains(response, "You already started the poll in this browser")
        self.assertNotIn(uuid_key(self.event), self.client.session)

    def test_resume_replaces_other_participant_after_confirmation(self):
        """
        Test: Confirming replaces another participant stored in the session
        """
        other = EventParticipant.objects.create(event=self.event, name="Other")
        self._set_session_participant(other)
        self.client.post(self._resume_url(self.participant.uuid))
        self.assertEqual(self.client.session[uuid_key(self.event)], str(self.participant.uuid))

    def test_resume_same_participant(self):
        """
        Test: Opening the personal link of the participant already stored in the session shows the overview directly
        """
        self._set_session_participant(self.participant)
        response = self.client.get(self._resume_url(self.participant.uuid))
        self.assertRedirects(response, self.overview_url)

    def test_resume_unknown_participant(self):
        """
        Test: Opening or confirming a link of a participant that does not exist (anymore)
        redirects to the start page
        """
        participant_uuid = self.participant.uuid
        self.participant.delete()
        for method in [self.client.get, self.client.post]:
            with self.subTest(method=method.__name__):
                response = method(self._resume_url(participant_uuid))
                self.assertRedirects(response, self.start_url)
                self.assertNotIn(uuid_key(self.event), self.client.session)
                warnings = [m for m in get_messages(response.wsgi_request) if m.level_tag == 'warning']
                self.assertEqual(len(warnings), 1)

    def test_resume_participant_of_other_event(self):
        """
        Test: The personal link only works for the event of the participant
        """
        other_event = Event.objects.exclude(pk=self.event.pk).first()
        other_event.active = True
        other_event.poll_hidden = False
        other_event.save()
        response = self.client.post(self._resume_url(self.participant.uuid, event=other_event))
        self.assertRedirects(response, reverse('poll:start', kwargs={'event_slug': other_event.slug}))
        self.assertNotIn(uuid_key(other_event), self.client.session)

    def test_resume_inactive_poll(self):
        """
        Test: The personal link cannot be used while the poll is hidden
        """
        self.event.poll_hidden = True
        self.event.save()
        response = self.client.post(self._resume_url(self.participant.uuid))
        self.assertRedirects(response, reverse('dashboard:dashboard_event', kwargs={'slug': self.event.slug}))
        self.assertNotIn(uuid_key(self.event), self.client.session)

    def test_overview_shows_resume_link(self):
        """
        Test: The overview shows the absolute personal link
        """
        self._set_session_participant(self.participant)
        response = self.client.get(self.overview_url)
        expected = f"http://testserver{self._resume_url(self.participant.uuid)}"
        self.assertEqual(response.context['resume_url'], expected)
        self.assertContains(response, expected)

    @override_settings(BASE_URL="https://ak.example.com/")
    def test_overview_resume_link_uses_base_url(self):
        """
        Test: The personal link uses the configured base URL instead of the scheme and host of the request
        (which may be wrong behind a reverse proxy)
        """
        self._set_session_participant(self.participant)
        response = self.client.get(self.overview_url)
        expected = f"https://ak.example.com{self._resume_url(self.participant.uuid)}"
        self.assertEqual(response.context['resume_url'], expected)
        self.assertContains(response, expected)


class PreferenceDraftTests(TestCase):
    """
    Tests for the server side of keeping unsaved preferences in the browser (see AKPreference/js/poll_autosave.js)
    """
    fixtures = ['model.json']

    def setUp(self):
        self.event = Event.objects.get(slug='kif42')
        self.event.poll_hidden = False
        self.event.save()
        self.participant = EventParticipant.objects.create(event=self.event, name="Participant")
        session = self.client.session
        session[uuid_key(self.event)] = str(self.participant.uuid)
        session.save()
        self.overview_url = reverse('poll:overview', kwargs={'event_slug': self.event.slug})
        # Category 4 contains AKs 1 and 4
        self.url = reverse('poll:preferences-enter', kwargs={'event_slug': self.event.slug, 'category_pk': 4})

    def _post(self, preference):
        return self.client.post(self.url, {
            'participant_marker': participant_marker(self.participant.uuid),
            'form-TOTAL_FORMS': '2',
            'form-INITIAL_FORMS': '0',
            'form-MIN_NUM_FORMS': '0',
            'form-MAX_NUM_FORMS': '1000',
            'form-0-ak': 1,
            'form-0-preference': preference,
            'form-1-ak': 4,
            'form-1-preference': 0,
        })

    def _key(self, category_pk=4):
        return draft_storage_key(self.event, self.participant.uuid, category_pk)

    def test_draft_key(self):
        """
        Test: The draft key depends on event, participant and category
        """
        self.assertEqual(self._key(), f"{draft_storage_prefix(self.event, self.participant.uuid)}4")
        other = EventParticipant.objects.create(event=self.event, name="Other")
        self.assertNotEqual(draft_storage_key(self.event, other.uuid, 4), self._key())
        response = self.client.get(self.url)
        self.assertEqual(response.context['draft_storage_key'], self._key())
        self.assertContains(response, f'data-draft-key="{self._key()}"')
        self.assertContains(response, 'AKPreference/js/poll_autosave.js')

    def test_draft_key_does_not_contain_uuid(self):
        """
        Test: The uuid of the participant grants access, so it is not stored in plain text in the browser
        """
        self.assertNotIn(str(self.participant.uuid), self._key())
        self.assertNotIn(self.participant.uuid.hex, self._key())

    def test_draft_prefix_does_not_match_other_events(self):
        """
        Test: The draft prefix of an event does not match the keys of an event whose slug starts with the same text
        """
        other_event = Event.objects.exclude(pk=self.event.pk).first()
        other_event.slug = f"{self.event.slug}_2"
        for participant_uuid in [self.participant.uuid, uuid.uuid4()]:
            with self.subTest(participant_uuid=participant_uuid):
                self.assertFalse(draft_storage_key(other_event, participant_uuid, 4)
                                 .startswith(draft_storage_prefix(self.event, self.participant.uuid)))

    def test_draft_discarded_after_saving(self):
        """
        Test: After saving successfully, the overview discards the draft of the category once
        """
        # Do not fetch the overview in assertRedirects, since that would already discard the draft
        self.assertRedirects(self._post(2), self.overview_url, fetch_redirect_response=False)
        response = self.client.get(self.overview_url)
        self.assertEqual(response.context['saved_draft_keys'], [self._key()])
        self.assertContains(response, self._key())
        self.assertNotIn(saved_drafts_key(self.event), self.client.session)
        self.assertEqual(self.client.get(self.overview_url).context['saved_draft_keys'], [])

    def test_saved_draft_of_other_participant_not_discarded(self):
        """
        Test: After saving as one participant and switching to another one via the personal link,
        the overview only discards the draft of the participant who saved, not the draft of the same category
        of the other participant
        """
        self.assertRedirects(self._post(2), self.overview_url, fetch_redirect_response=False)
        other_participant = EventParticipant.objects.create(event=self.event, name="Other participant")
        resume_url = reverse('poll:resume', kwargs={'event_slug': self.event.slug,
                                                    'participant_uuid': other_participant.uuid})
        self.assertRedirects(self.client.post(resume_url), self.overview_url, fetch_redirect_response=False)
        response = self.client.get(self.overview_url)
        self.assertEqual(response.context['saved_draft_keys'], [self._key()])
        self.assertNotContains(response, draft_storage_key(self.event, other_participant.uuid, 4))

    def test_draft_kept_when_saving_fails(self):
        """
        Test: If the submitted preferences are invalid, the draft is not discarded
        """
        response = self._post(5)
        self.assertEqual(response.status_code, 200)
        self.assertNotIn(saved_drafts_key(self.event), self.client.session)

    def test_saved_preference_rendered_after_invalid_submit(self):
        """
        Test: If the form is displayed again after validation errors, each row still knows its saved preference,
        so the submitted (unsaved) choices are kept in the draft
        """
        AKPreference.objects.create(event=self.event, participant=self.participant, ak_id=1, preference=1)
        response = self.client.post(self.url, {
            'participant_marker': participant_marker(self.participant.uuid),
            'form-TOTAL_FORMS': '2',
            'form-INITIAL_FORMS': '1',
            'form-MIN_NUM_FORMS': '0',
            'form-MAX_NUM_FORMS': '1000',
            'form-0-id': AKPreference.objects.get(participant=self.participant, ak_id=1).pk,
            'form-0-ak': 1,
            'form-0-preference': 2,
            'form-1-ak': 4,
            'form-1-preference': 5,
        })
        self.assertEqual(response.status_code, 200)
        # Independent of the whitespace in the template
        self.assertRegex(response.content.decode(), r'data-poll-ak="1"\s+data-saved-preference="1"')
        self.assertRegex(response.content.decode(), r'data-poll-ak="4"\s+data-saved-preference="0"')


class DeleteParticipantTests(TestCase):
    """
    Tests for participants deleting their information and preferences
    """
    fixtures = ['model.json']

    def setUp(self):
        self.event = Event.objects.get(slug='kif42')
        self.event.poll_hidden = False
        self.event.save()
        self.participant = EventParticipant.objects.create(event=self.event, name="Participant")
        AKPreference.objects.create(event=self.event, participant=self.participant, ak_id=1, preference=2)
        session = self.client.session
        session[uuid_key(self.event)] = str(self.participant.uuid)
        session.save()
        self.delete_url = reverse('poll:participant-delete', kwargs={'event_slug': self.event.slug})
        self.deleted_url = reverse('poll:deleted', kwargs={'event_slug': self.event.slug})

    def _marker(self, participant=None):
        return {'participant_marker': participant_marker((participant or self.participant).uuid)}

    def test_delete(self):
        """
        Test: Deleting removes participant and preferences, clears the session and shows the confirmation once
        """
        response = self.client.post(self.delete_url, self._marker())
        self.assertRedirects(response, self.deleted_url, fetch_redirect_response=False)
        self.assertFalse(EventParticipant.objects.filter(pk=self.participant.pk).exists())
        self.assertFalse(AKPreference.objects.filter(participant_id=self.participant.pk).exists())
        self.assertNotIn(uuid_key(self.event), self.client.session)
        response = self.client.get(self.deleted_url)
        self.assertContains(response, "Your information and preferences were deleted.", count=1)

    def test_deleted_page_only_shown(self):
        """
        Test: The confirmation page cannot be submitted
        """
        self.assertEqual(self.client.post(self.deleted_url).status_code, 405)

    def test_drafts_discarded_after_deletion(self):
        """
        Test: Only after the deletion succeeded, the next page discards the drafts of the deleted participant once
        """
        self.assertNotContains(self.client.get(self.delete_url), 'data-draft-prefix')
        prefix = draft_storage_prefix(self.event, self.participant.uuid)
        self.client.post(self.delete_url, self._marker())
        response = self.client.get(self.deleted_url)
        self.assertEqual(response.status_code, 200)
        self.assertContains(response, f'data-draft-prefix="{prefix}"')
        self.assertNotIn(discard_drafts_key(self.event), self.client.session)
        # Only shown once
        self.assertRedirects(self.client.get(self.deleted_url),
                             reverse('dashboard:dashboard_event', kwargs={'slug': self.event.slug}))

    def test_drafts_kept_when_deletion_fails(self):
        """
        Test: If the deletion fails (e.g., because the session expired), the drafts are not discarded
        """
        session = self.client.session
        del session[uuid_key(self.event)]
        session.save()
        response = self.client.post(self.delete_url)
        self.assertRedirects(response, reverse('poll:start', kwargs={'event_slug': self.event.slug}))
        self.assertTrue(EventParticipant.objects.filter(pk=self.participant.pk).exists())
        self.assertNotIn(discard_drafts_key(self.event), self.client.session)


class SwitchedParticipantTests(TestCase):
    """
    Tests for submitting forms that were shown for another participant than the one now in the session
    (e.g., after opening the personal link of another participant in another tab)
    """
    fixtures = ['model.json']

    def setUp(self):
        self.event = Event.objects.get(slug='kif42')
        self.event.poll_hidden = False
        self.event.save()
        self.first = EventParticipant.objects.create(event=self.event, name="First", institution="Uni A")
        self.second = EventParticipant.objects.create(event=self.event, name="Second", institution="Uni B")
        AKPreference.objects.create(event=self.event, participant=self.second, ak_id=1, preference=1)
        self.overview_url = reverse('poll:overview', kwargs={'event_slug': self.event.slug})
        self.preferences_url = reverse('poll:preferences-enter',
                                       kwargs={'event_slug': self.event.slug, 'category_pk': 4})
        self.update_url = reverse('poll:participant-update', kwargs={'event_slug': self.event.slug})
        self.delete_url = reverse('poll:participant-delete', kwargs={'event_slug': self.event.slug})
        self._set_session_participant(self.first)

    def _set_session_participant(self, participant):
        session = self.client.session
        session[uuid_key(self.event)] = str(participant.uuid)
        session.save()

    def _assert_rejected(self, response):
        self.assertRedirects(response, self.overview_url, fetch_redirect_response=False)
        warnings = [m for m in get_messages(response.wsgi_request) if m.level_tag == 'warning']
        self.assertEqual(len(warnings), 1)

    def test_forms_contain_marker(self):
        """
        Test: The forms contain the marker of the participant they are shown for
        """
        marker = participant_marker(self.first.uuid)
        for url in [self.preferences_url, self.update_url, self.delete_url]:
            with self.subTest(url=url):
                self.assertContains(self.client.get(url),
                                    f'<input type="hidden" name="participant_marker" value="{marker}">')

    def test_delete_form_of_other_participant(self):
        """
        Test: A delete form shown for the first participant does not delete the second one
        """
        self._set_session_participant(self.second)
        self._assert_rejected(self.client.post(self.delete_url,
                                               {'participant_marker': participant_marker(self.first.uuid)}))
        self.assertTrue(EventParticipant.objects.filter(pk=self.second.pk).exists())
        self.assertTrue(EventParticipant.objects.filter(pk=self.first.pk).exists())
        self.assertNotIn(discard_drafts_key(self.event), self.client.session)

    def test_update_form_of_other_participant(self):
        """
        Test: An update form shown for the first participant does not change the second one
        """
        self._set_session_participant(self.second)
        self._assert_rejected(self.client.post(self.update_url, {
            'participant_marker': participant_marker(self.first.uuid), 'name': "First", 'institution': "Uni A",
        }))
        self.second.refresh_from_db()
        self.assertEqual((self.second.name, self.second.institution), ("Second", "Uni B"))

    def test_preferences_form_of_other_participant(self):
        """
        Test: A preferences form shown for the first participant does not save preferences for the second one
        and does not let the overview discard the draft of the second one
        """
        self._set_session_participant(self.second)
        self._assert_rejected(self.client.post(self.preferences_url, {
            'participant_marker': participant_marker(self.first.uuid),
            'form-TOTAL_FORMS': '2', 'form-INITIAL_FORMS': '0', 'form-MIN_NUM_FORMS': '0',
            'form-MAX_NUM_FORMS': '1000', 'form-0-ak': 1, 'form-0-preference': 2,
            'form-1-ak': 4, 'form-1-preference': 2,
        }))
        self.assertCountEqual(self.second.akpreference_set.values_list('ak', 'preference'), [(1, 1)])
        self.assertFalse(self.first.akpreference_set.exists())
        self.assertNotIn(saved_drafts_key(self.event), self.client.session)

    def test_submit_without_marker(self):
        """
        Test: Submissions without marker are rejected
        """
        self._assert_rejected(self.client.post(self.delete_url))
        self.assertTrue(EventParticipant.objects.filter(pk=self.first.pk).exists())

    def test_delete_request_rejected(self):
        """
        Test: DELETE requests (without form data) do not delete the participant
        """
        self._assert_rejected(self.client.delete(self.delete_url))
        self.assertTrue(EventParticipant.objects.filter(pk=self.first.pk).exists())


class ParticipantUUIDExposureTests(TestCase):
    """
    Tests that the uuid of participants (which grants access to the poll, see ResumePollView) is not exposed
    """
    fixtures = ['model.json']

    def setUp(self):
        self.event = Event.objects.get(slug='kif42')
        self.participant = EventParticipant.objects.create(event=self.event, name="Victim", institution="Uni X")
        self.export_url = f"/{self.event.slug}/api/solver-export/"

    def test_str_does_not_contain_uuid(self):
        """
        Test: The string representation (used e.g. in the solver export) does not contain the uuid
        """
        self.assertNotIn(str(self.participant.uuid), str(self.participant))
        self.assertEqual(str(self.participant), f"Victim (Uni X) [{self.participant.pk}]")
        anonymous = EventParticipant.objects.create(event=self.event)
        self.assertEqual(str(anonymous), f"Anonymous {anonymous.pk}")

    def test_export_api_only_for_staff(self):
        """
        Test: The solver export API (containing personal data of participants) is only available for staff users
        """
        self.assertIn(self.client.get(self.export_url).status_code, (401, 403))
        user = get_user_model().objects.create_user(username="regular", password="password")
        self.client.force_login(user)
        self.assertEqual(self.client.get(self.export_url).status_code, 403)
        user.is_staff = True
        user.save()
        response = self.client.get(self.export_url)
        self.assertEqual(response.status_code, 200)
        self.assertNotContains(response, str(self.participant.uuid))


class BaseURLCheckTests(TestCase):
    """
    Tests for the system check of the configured base URL
    """
    fixtures = ['model.json']

    def test_valid_base_urls(self):
        """
        Test: Unset base URLs and base URLs consisting of scheme and host are accepted
        """
        for base_url in [None, "", "https://ak.example.com", "https://ak.example.com/", "http://localhost:8000"]:
            with self.subTest(base_url=base_url), override_settings(BASE_URL=base_url):
                self.assertEqual(check_base_url(None), [])

    def test_invalid_base_urls(self):
        """
        Test: Base URLs without http(s) scheme or host, with path, query, fragment, credentials, whitespace
        or invalid port, or that are not strings, are rejected
        """
        for base_url in ["ak.example.com", "ftp://ak.example.com", "https://", "https://ak.example.com/ak",
                         "https://ak.example.com/?a=b", "https://ak.example.com/#a", "https://ak.example.com:port",
                         # Dropped or normalized by urlsplit, but would end up in the links
                         "https://ak.example.com/#", "https://ak.example.com?", " https://ak.example.com",
                         "https://ak.example.com ", "https://user:pw@ak.example.com",
                         # Not a string (e.g., trailing comma)
                         ("https://ak.example.com",)]:
            with self.subTest(base_url=base_url), override_settings(BASE_URL=base_url):
                errors = check_base_url(None)
                self.assertEqual([error.id for error in errors], ["AKPreference.E001"])

    def test_invalid_type_falls_back_to_request(self):
        """
        Test: A base URL that is not a string does not break the overview, the link is built from the request
        """
        event = Event.objects.get(slug='kif42')
        event.poll_hidden = False
        event.save()
        participant = EventParticipant.objects.create(event=event, name="Participant")
        session = self.client.session
        session[uuid_key(event)] = str(participant.uuid)
        session.save()
        with override_settings(BASE_URL=("https://ak.example.com",)):
            response = self.client.get(reverse('poll:overview', kwargs={'event_slug': event.slug}))
        self.assertEqual(response.status_code, 200)
        self.assertTrue(response.context['resume_url'].startswith("http://testserver/"))
