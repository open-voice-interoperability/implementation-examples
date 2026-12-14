import json
import sys
import unittest
from pathlib import Path
from unittest.mock import patch

ROOT = Path(__file__).resolve().parents[1]
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))
CONVENER_SERVICE = ROOT / "convener_service"
if str(CONVENER_SERVICE) not in sys.path:
    sys.path.insert(0, str(CONVENER_SERVICE))

import convener


def conversant_record(agent_key, floor_granted=False):
    """Flat {speakerUri, serviceUrl, floorGranted} shape -- what
    _conversant_records() already produces, and what
    _decide_for_human_utterance/_decide_for_specialist_reply take
    directly."""
    info = convener.AGENTS[agent_key]
    return {"speakerUri": f"tag:{agent_key}", "serviceUrl": info["url"], "floorGranted": floor_granted}


def wrapped_conversant(agent_key):
    """The raw conversation.conversants wire shape (identification-wrapped)
    that _conversant_records() itself parses -- for tests that go through
    _decide_delegated_utterance, which calls _conversant_records internally."""
    record = conversant_record(agent_key)
    return {"identification": record}


ALL_RECORDS = [conversant_record(k) for k in convener.FULL_ANALYSIS_SEQUENCE]
ALL_WRAPPED_RECORDS = [wrapped_conversant(k) for k in convener.FULL_ANALYSIS_SEQUENCE]

# A non-specialist agent the user added from the Planner page.
GUEST_RECORD = {"speakerUri": "http://localhost:8767", "serviceUrl": "http://localhost:8767/", "floorGranted": True}


class DecideForHumanUtteranceTests(unittest.TestCase):
    def test_invite_only_returns_invite_events_for_not_yet_invited(self):
        with patch.object(convener, "classify_utterance", return_value={"action": "invite_only", "addressed_agent_key": None, "agent_keys": []}):
            events = convener._decide_for_human_utterance("invite your specialists", "", 50, [])

        self.assertEqual(len(events), len(convener.FULL_ANALYSIS_SEQUENCE))
        self.assertTrue(all(isinstance(e, convener.InviteEvent) for e in events))

    def test_invite_only_skips_already_invited(self):
        already_invited = [conversant_record("nutrition")]
        with patch.object(convener, "classify_utterance", return_value={"action": "invite_only", "addressed_agent_key": None, "agent_keys": []}):
            events = convener._decide_for_human_utterance("invite your specialists", "", 50, already_invited)

        self.assertEqual(len(events), len(convener.FULL_ANALYSIS_SEQUENCE) - 1)

    def test_invite_only_when_everyone_already_invited_returns_status_text(self):
        with patch.object(convener, "classify_utterance", return_value={"action": "invite_only", "addressed_agent_key": None, "agent_keys": []}):
            events = convener._decide_for_human_utterance("invite your specialists", "", 50, ALL_RECORDS)

        self.assertEqual(len(events), 1)
        self.assertIsInstance(events[0], convener.UtteranceEvent)

    def test_invite_only_with_team_scope_invites_only_that_team(self):
        classification = {"action": "invite_only", "addressed_agent_key": None, "agent_keys": convener.SUPPLY_CHAIN_AGENTS}
        with patch.object(convener, "classify_utterance", return_value=classification):
            events = convener._decide_for_human_utterance("invite the supply chain team", "", 50, [])

        self.assertEqual(len(events), len(convener.SUPPLY_CHAIN_AGENTS))
        self.assertTrue(all(isinstance(e, convener.InviteEvent) for e in events))
        invited_urls = {e.to.serviceUrl for e in events}
        self.assertEqual(invited_urls, {convener.AGENTS[k]["url"] for k in convener.SUPPLY_CHAIN_AGENTS})

    def test_ask_specific_agent_grants_the_one_addressed_without_repeating_the_question(self):
        # Every agent already heard the user's own (public) question; the
        # grant alone is the addressed agent's cue to answer it.
        classification = {"action": "ask_specific_agent", "addressed_agent_key": "procurement", "agent_keys": []}
        with patch.object(convener, "classify_utterance", return_value=classification):
            events = convener._decide_for_human_utterance("procurement specialist, what about pricing?", "", 50, ALL_RECORDS)

        self.assertEqual(len(events), 1)
        self.assertIsInstance(events[0], convener.GrantFloorEvent)
        self.assertEqual(events[0].to.serviceUrl, convener.AGENTS["procurement"]["url"])

    def test_ask_specific_agent_revokes_every_other_currently_granted_agent(self):
        # Regression test: a stale grant left over from an earlier
        # full-sweep/round-robin turn (or floor_router.py's own <=2-agent
        # free-cross-talk exception) must not let an unaddressed agent
        # reply just because it still holds the floor when the broadcast
        # question reaches it.
        records = [
            conversant_record("nutrition", floor_granted=True),
            conversant_record("procurement", floor_granted=True),
            conversant_record("shopping_list", floor_granted=False),
        ]
        classification = {"action": "ask_specific_agent", "addressed_agent_key": "procurement", "agent_keys": []}
        with patch.object(convener, "classify_utterance", return_value=classification):
            events = convener._decide_for_human_utterance("procurement specialist, what about pricing?", "", 50, records)

        revoke_events = [e for e in events if isinstance(e, convener.RevokeFloorEvent)]
        self.assertEqual(len(revoke_events), 1)
        self.assertEqual(revoke_events[0].to.serviceUrl, convener.AGENTS["nutrition"]["url"])
        # The addressed agent itself is granted, never revoked, even
        # though it was already in the granted list.
        grant_events = [e for e in events if isinstance(e, convener.GrantFloorEvent)]
        self.assertEqual(len(grant_events), 1)
        self.assertEqual(grant_events[0].to.serviceUrl, convener.AGENTS["procurement"]["url"])
        # Revokes happen before the addressed agent is granted.
        self.assertIsInstance(events[0], convener.RevokeFloorEvent)
        self.assertIsInstance(events[-1], convener.GrantFloorEvent)

    def test_ask_specific_agent_with_nobody_else_granted_issues_no_revokes(self):
        classification = {"action": "ask_specific_agent", "addressed_agent_key": "procurement", "agent_keys": []}
        with patch.object(convener, "classify_utterance", return_value=classification):
            events = convener._decide_for_human_utterance("procurement specialist, what about pricing?", "", 50, ALL_RECORDS)

        self.assertFalse(any(isinstance(e, convener.RevokeFloorEvent) for e in events))

    def test_round_robin_grants_only_the_first_agent(self):
        classification = {"action": "ask_agents", "addressed_agent_key": None, "agent_keys": ["nutrition", "procurement", "shopping_list"]}
        with patch.object(convener, "classify_utterance", return_value=classification):
            events = convener._decide_for_human_utterance("evaluate this menu", "round_robin", 50, ALL_RECORDS)

        # Just the grant: the first agent answers the question it already heard.
        self.assertEqual(len(events), 1)
        self.assertIsInstance(events[0], convener.GrantFloorEvent)
        self.assertEqual(events[0].to.serviceUrl, convener.AGENTS["nutrition"]["url"])

    def test_round_robin_revokes_a_stale_specialist_grant_but_not_guests(self):
        classification = {"action": "ask_agents", "addressed_agent_key": None, "agent_keys": ["nutrition", "procurement"]}
        records = [conversant_record(k, floor_granted=(k == "inventory")) for k in convener.FULL_ANALYSIS_SEQUENCE]
        records.append(dict(GUEST_RECORD))  # granted, e.g. still answering the request
        with patch.object(convener, "classify_utterance", return_value=classification):
            events = convener._decide_for_human_utterance("evaluate this menu", "round_robin", 50, records)

        revoked = [e.to.serviceUrl for e in events if isinstance(e, convener.RevokeFloorEvent)]
        self.assertEqual(revoked, [convener.AGENTS["inventory"]["url"]])
        self.assertIsInstance(events[-1], convener.GrantFloorEvent)
        self.assertEqual(events[-1].to.serviceUrl, convener.AGENTS["nutrition"]["url"])

    def test_full_sweep_grants_everyone_without_repeating_the_question(self):
        classification = {"action": "ask_agents", "addressed_agent_key": None, "agent_keys": ["nutrition", "procurement", "shopping_list"]}
        with patch.object(convener, "classify_utterance", return_value=classification):
            events = convener._decide_for_human_utterance("evaluate this menu", "", 50, ALL_RECORDS)

        grant_events = [e for e in events if isinstance(e, convener.GrantFloorEvent)]
        utterance_events = [e for e in events if isinstance(e, convener.UtteranceEvent)]
        self.assertEqual(len(grant_events), 3)
        self.assertEqual({e.to.serviceUrl for e in grant_events}, {convener.AGENTS[k]["url"] for k in ("nutrition", "procurement", "shopping_list")})
        self.assertEqual(utterance_events, [])  # each answers the question it already heard

    def test_max_words_appends_instruction_to_question_text(self):
        # Used when the convener relays a private question in the user's voice.
        text = convener._question_text("how many calories?", 125)
        self.assertIn("Write approximately 125 words", text)
        self.assertIn("address EVERY one of them", text)

    def test_handle_envelope_json_uses_openfloor_1_1_0_schema_version(self):
        dialog = convener.DialogEvent(speakerUri="tag:user")
        text_feature = convener.TextFeature()
        text_feature.tokens = [convener.Token(value="hello")]
        dialog.features = {"text": text_feature}

        envelope = convener.Envelope(
            conversation=convener.Conversation(id="conv:spec-check"),
            sender=convener.Sender(speakerUri="tag:user", serviceUrl="https://example.test/user"),
            schema=convener.Schema(version="1.1.0", url="https://openvoicenetwork.org/schema"),
            events=[convener.UtteranceEvent(dialogEvent=dialog)],
        )

        payload = envelope.to_json(as_payload=True)
        response = json.loads(convener.handle_envelope_json(payload))

        self.assertEqual(response["openFloor"]["schema"]["version"], "1.1.0")

    def test_default_max_words_does_not_append_instruction(self):
        text = convener._question_text("how many calories?", convener.MAX_RESPONSE_WORDS)
        self.assertNotIn("[Write approximately", text)


def convener_text(event):
    return event.dialogEvent.features["text"].tokens[0].value


class DecideForSpecialistReplyTests(unittest.TestCase):
    def setUp(self):
        convener._paused_rounds.clear()
        self.addCleanup(convener._paused_rounds.clear)

    def test_round_robin_pauses_for_feedback_before_the_next_agent(self):
        classification = {"action": "ask_agents", "addressed_agent_key": None, "agent_keys": ["nutrition", "procurement", "shopping_list"]}
        with patch.object(convener, "classify_utterance", return_value=classification):
            events = convener._decide_for_specialist_reply(
                "tag:nutrition", "round_robin", "evaluate this menu", 50, ["tag:nutrition"], ALL_RECORDS, conv_id="c1"
            )

        self.assertIsInstance(events[0], convener.RevokeFloorEvent)
        self.assertEqual(events[0].to.speakerUri, "tag:nutrition")
        # No grant: the next agent waits for the user's feedback.
        self.assertFalse(any(isinstance(e, convener.GrantFloorEvent) for e in events))
        self.assertIsInstance(events[-1], convener.UtteranceEvent)
        prompt = convener_text(events[-1])
        self.assertIn("Nutrition Specialist's answer", prompt)  # what the feedback is about
        self.assertIn("revise", prompt)
        self.assertIn("Procurement Specialist", prompt)  # who's next
        saved = convener._paused_rounds["c1"]
        self.assertEqual(saved["remaining"], ["procurement", "shopping_list"])
        self.assertEqual(saved["question"], "evaluate this menu")
        self.assertEqual(saved["last_key"], "nutrition")
        self.assertTrue(saved["awaiting_user"])

    def test_the_answer_is_saved_for_a_possible_revision(self):
        classification = {"action": "ask_agents", "addressed_agent_key": None, "agent_keys": ["nutrition", "procurement"]}
        with patch.object(convener, "classify_utterance", return_value=classification):
            convener._decide_for_specialist_reply(
                "tag:nutrition", "round_robin", "evaluate this menu", 50, ["tag:nutrition"], ALL_RECORDS,
                conv_id="c1", answer_text="About 450 kcal per plate",
            )
        self.assertEqual(convener._paused_rounds["c1"]["last_answer"], "About 450 kcal per plate")

    def test_round_robin_pause_revokes_the_speaker_once_and_any_stale_grant(self):
        classification = {"action": "ask_agents", "addressed_agent_key": None, "agent_keys": ["nutrition", "procurement"]}
        records = [conversant_record(k, floor_granted=k in ("nutrition", "inventory")) for k in convener.FULL_ANALYSIS_SEQUENCE]
        records.append(GUEST_RECORD)
        with patch.object(convener, "classify_utterance", return_value=classification):
            events = convener._decide_for_specialist_reply(
                "tag:nutrition", "round_robin", "evaluate this menu", 50, ["tag:nutrition"], records, conv_id="c1"
            )

        revoked = [e.to.speakerUri for e in events if isinstance(e, convener.RevokeFloorEvent)]
        self.assertEqual(revoked, ["tag:nutrition", "tag:inventory"])  # the guest keeps its floor

    def test_reply_in_a_resumed_round_pauses_again_including_after_the_last_agent(self):
        convener._set_paused_round("c1", {"question": "evaluate this menu", "max_words": 50,
                                          "remaining": ["procurement", "shopping_list"], "feedback": [],
                                          "current": "procurement", "awaiting_user": False})
        with patch.object(convener, "classify_utterance") as mocked:
            events = convener._decide_for_specialist_reply(
                "tag:procurement", "round_robin", "make it vegetarian", 50, ["tag:procurement"], ALL_RECORDS,
                conv_id="c1", answer_text="Buy lentils in bulk",
            )
        mocked.assert_not_called()  # the saved round decides, not the feedback text
        self.assertIn("Shopping List Specialist", convener_text(events[-1]))
        saved = convener._paused_rounds["c1"]
        self.assertEqual(saved["remaining"], ["shopping_list"])
        self.assertEqual((saved["last_key"], saved["last_answer"]), ("procurement", "Buy lentils in bulk"))

        # The last specialist's answer gets a pause too, so it can be revised.
        saved.update(current="shopping_list", awaiting_user=False)
        events = convener._decide_for_specialist_reply(
            "tag:shopping_list", "round_robin", "continue", 50, ["tag:shopping_list"], ALL_RECORDS, conv_id="c1"
        )
        self.assertIsInstance(events[0], convener.RevokeFloorEvent)
        prompt = convener_text(events[-1])
        self.assertIn("Shopping List Specialist's answer", prompt)
        self.assertIn("That's everyone", prompt)
        self.assertEqual(convener._paused_rounds["c1"]["remaining"], [])
        self.assertTrue(convener._paused_rounds["c1"]["awaiting_user"])

    def test_a_revision_is_paused_on_again_without_moving_the_round_on(self):
        convener._set_paused_round("c1", {"question": "evaluate this menu", "max_words": 50,
                                          "remaining": ["shopping_list"], "feedback": ["less salt"],
                                          "last_key": "procurement", "current": "procurement", "awaiting_user": False})
        events = convener._decide_for_specialist_reply(
            "tag:procurement", "round_robin", "less salt", 50, ["tag:procurement"], ALL_RECORDS,
            conv_id="c1", answer_text="Revised: low-sodium stock",
        )
        self.assertIn("Procurement Specialist's answer", convener_text(events[-1]))
        saved = convener._paused_rounds["c1"]
        self.assertEqual(saved["remaining"], ["shopping_list"])
        self.assertEqual(saved["last_answer"], "Revised: low-sodium stock")

    def test_reply_from_someone_other_than_the_current_agent_leaves_the_round_alone(self):
        convener._set_paused_round("c1", {"question": "q", "max_words": 50, "remaining": ["procurement"],
                                          "feedback": [], "current": None, "awaiting_user": True})
        events = convener._decide_for_specialist_reply(
            "tag:nutrition", "round_robin", "private q", 50, ["tag:nutrition"], ALL_RECORDS, conv_id="c1"
        )
        self.assertEqual(len(events), 1)
        self.assertIsInstance(events[0], convener.RevokeFloorEvent)
        self.assertEqual(convener._paused_rounds["c1"]["remaining"], ["procurement"])

    def test_round_robin_last_agent_is_revoked_and_paused_on(self):
        classification = {"action": "ask_agents", "addressed_agent_key": None, "agent_keys": ["nutrition", "procurement"]}
        with patch.object(convener, "classify_utterance", return_value=classification):
            events = convener._decide_for_specialist_reply(
                "tag:procurement", "round_robin", "evaluate this menu", 50, ["tag:nutrition", "tag:procurement"], ALL_RECORDS,
                conv_id="c1",
            )

        self.assertIsInstance(events[0], convener.RevokeFloorEvent)
        self.assertEqual(events[0].to.speakerUri, "tag:procurement")
        self.assertFalse(any(isinstance(e, convener.GrantFloorEvent) for e in events))
        self.assertIn("That's everyone", convener_text(events[-1]))

    def test_full_sweep_always_revokes_only_the_speaker(self):
        # floor_router.py itself now closes a specialist's own floor
        # synchronously, right before broadcasting its reply, whenever more
        # than 2 non-convener conversants are registered -- this courtesy
        # copy always arrives strictly AFTER that already happened, so for
        # that case this is a harmless, idempotent echo: revoke just the
        # speaker, nothing more. round_turn_order is irrelevant to this
        # decision now.
        with patch.object(convener, "classify_utterance") as mocked_classify:
            events = convener._decide_for_specialist_reply(
                "tag:nutrition", "", "evaluate this menu", 50, [], ALL_RECORDS
            )

        mocked_classify.assert_not_called()
        self.assertEqual(len(events), 1)
        self.assertIsInstance(events[0], convener.RevokeFloorEvent)
        self.assertEqual(events[0].to.speakerUri, "tag:nutrition")

    def test_full_sweep_with_two_specialists_still_revokes_the_speaker(self):
        # With exactly 2 specialists, floor_router.py deliberately skips its
        # own auto-revoke so the pair can exchange one round of replies --
        # but this decision must still unconditionally revoke the speaker
        # once it's asked: it's the only remaining backstop against the two
        # of them broadcasting to each other forever (each replies to any
        # utterance while granted -- confirmed via a real hang when this
        # was special-cased away too).
        two_records = [conversant_record("nutrition"), conversant_record("procurement")]
        with patch.object(convener, "classify_utterance") as mocked_classify:
            events = convener._decide_for_specialist_reply(
                "tag:nutrition", "", "evaluate this menu", 50, [], two_records
            )

        mocked_classify.assert_not_called()
        self.assertEqual(len(events), 1)
        self.assertIsInstance(events[0], convener.RevokeFloorEvent)
        self.assertEqual(events[0].to.speakerUri, "tag:nutrition")

    def test_missing_question_text_only_revokes_the_speaker(self):
        with patch.object(convener, "classify_utterance") as mocked_classify:
            events = convener._decide_for_specialist_reply(
                "tag:nutrition", "round_robin", "", 50, [], ALL_RECORDS
            )

        mocked_classify.assert_not_called()
        self.assertEqual(len(events), 1)
        self.assertIsInstance(events[0], convener.RevokeFloorEvent)
        self.assertEqual(events[0].to.speakerUri, "tag:nutrition")

    def test_directly_addressed_agents_reply_does_not_advance_to_another_agent(self):
        # Regression test: ask_specific_agent's own agent_keys is always
        # [], which previously fell back to the full invited roster here,
        # asking every OTHER invited agent the SAME direct-address
        # question the addressed agent had just answered.
        classification = {"action": "ask_specific_agent", "addressed_agent_key": "nutrition", "agent_keys": []}
        with patch.object(convener, "classify_utterance", return_value=classification):
            events = convener._decide_for_specialist_reply(
                "tag:nutrition", "round_robin", "Nutrition Specialist, how many calories in rice?", 50, ["tag:nutrition"], ALL_RECORDS
            )

        self.assertEqual(len(events), 1)
        self.assertIsInstance(events[0], convener.RevokeFloorEvent)
        self.assertEqual(events[0].to.speakerUri, "tag:nutrition")


class UserReplyToPauseTests(unittest.TestCase):
    def setUp(self):
        convener._paused_rounds.clear()
        self.addCleanup(convener._paused_rounds.clear)
        # The LLM check of a reply the phrase lists can't place; each test says which.
        patcher = patch.object(convener, "_classify_reply_at_pause", return_value="feedback")
        self.feedback_check = patcher.start()
        self.addCleanup(patcher.stop)

    def _pause(self, conv_id="c1", max_words=120, feedback=None, remaining=("procurement", "shopping_list")):
        convener._set_paused_round(conv_id, {"question": "plan next week's lunches", "max_words": max_words,
                                             "remaining": list(remaining), "feedback": feedback or [],
                                             "last_key": "nutrition", "last_answer": "Day 1: chicken curry, 650 kcal",
                                             "current": None, "awaiting_user": True})

    def _reply(self, text, routing_mode="round_robin"):
        return convener._decide_delegated_utterance(
            DecideDelegatedUtteranceDispatchTests._utterance_event(None, "tag:human", text, text, round_routing_mode=routing_mode),
            {"id": "c1", "conversants": ALL_WRAPPED_RECORDS},
        )

    def test_feedback_sends_the_answer_back_to_its_specialist_for_revision(self):
        self._pause(feedback=["fewer fried dishes (on the Menu Designer's answer)"])
        with patch.object(convener, "classify_utterance") as mocked:
            events = self._reply("make it vegetarian")
        mocked.assert_not_called()
        self.assertEqual(self.feedback_check.call_args.args, ("make it vegetarian", "plan next week's lunches", "nutrition"))

        handoff, grant = events[-2], events[-1]
        self.assertIsInstance(handoff, convener.UtteranceEvent)
        self.assertIsInstance(grant, convener.GrantFloorEvent)
        # Back to the specialist that gave the answer -- not on to the next one.
        self.assertEqual(grant.to.serviceUrl, convener.AGENTS["nutrition"]["url"])
        # Public, in the convener's voice, addressed to that specialist.
        self.assertEqual(handoff.to.serviceUrl, convener.AGENTS["nutrition"]["url"])
        self.assertFalse(handoff.to.private)
        self.assertEqual(handoff.dialogEvent.speakerUri, convener.CONVENER_MANIFEST.identification.speakerUri)
        text = convener_text(handoff)
        self.assertIn("revise your previous answer", text)
        self.assertIn("plan next week's lunches", text)
        self.assertIn("Day 1: chicken curry, 650 kcal", text)  # the answer being revised
        self.assertIn("make it vegetarian", text)
        self.assertIn("fewer fried dishes", text)  # earlier feedback still applies
        self.assertFalse(text.startswith("Nutrition"))  # would trip the agent's scope check
        self.assertEqual(handoff.dialogEvent.features["maxWords"].tokens[0].value, "120")

        saved = convener._paused_rounds["c1"]
        self.assertEqual(saved["current"], "nutrition")
        self.assertFalse(saved["awaiting_user"])
        self.assertEqual(saved["remaining"], ["procurement", "shopping_list"])  # the round hasn't moved on
        self.assertIn("make it vegetarian (on the Nutrition Specialist's answer)", saved["feedback"])

    def test_feedback_on_the_last_answer_is_revised_too(self):
        self._pause(remaining=())
        events = self._reply("too much sodium")
        self.assertIsInstance(events[-1], convener.GrantFloorEvent)
        self.assertEqual(events[-1].to.serviceUrl, convener.AGENTS["nutrition"]["url"])
        self.assertIn("too much sodium", convener_text(events[-2]))

    def test_a_very_long_answer_is_cut_when_quoted(self):
        self._pause()
        convener._paused_rounds["c1"]["last_answer"] = "x" * (convener._MAX_QUOTED_ANSWER_CHARS + 500)
        text = convener_text(self._reply("shorter please")[-2])
        self.assertLess(text.count("x"), convener._MAX_QUOTED_ANSWER_CHARS + 50)

    def test_a_new_request_at_the_pause_drops_the_round_and_is_routed_fresh(self):
        self._pause()
        self.feedback_check.return_value = "new"
        classification = {"action": "ask_agents", "addressed_agent_key": None, "agent_keys": ["nutrition"]}
        with patch.object(convener, "classify_utterance", return_value=classification) as mocked:
            events = self._reply("now plan a holiday party")
        mocked.assert_called_once()
        self.assertNotIn("c1", convener._paused_rounds)
        self.assertIsInstance(events[-1], convener.GrantFloorEvent)

    def test_continue_moves_to_the_next_agent_with_the_feedback_so_far(self):
        self._pause(feedback=["less salt"])
        for word in ("continue", "OK", "go on.", "No", "ok, looks good", "Looks great, thanks!",
                     "that's fine", "Perfect \U0001F44D", "sounds good to me, next please",
                     "I'm happy with that", "no changes", "nice work - move on", "thanks",
                     "Yep, let's hear from the next one", "That’s perfect, who's next?",
                     "oontinue", "Contineu.", "coninue"):
            convener._paused_rounds["c1"]["awaiting_user"] = True
            events = self._reply(word)
            self.assertIsInstance(events[-1], convener.GrantFloorEvent)
            self.assertEqual(events[-1].to.serviceUrl, convener.AGENTS["procurement"]["url"], word)
            self.assertEqual(convener._paused_rounds["c1"]["feedback"], ["less salt"], word)
            self.assertIn("less salt", convener_text(events[-2]))
        self.feedback_check.assert_not_called()

    def test_approval_with_a_change_is_feedback_not_continue(self):
        for text in ("looks good but less salt", "ok, make it vegetarian", "great, swap the curry",
                     "no, the portions are too big", "fine for Monday", "contents?", "routine"):
            self.assertIsNone(convener._quick_pause_reply(text), text)

    def test_the_llm_decides_replies_the_phrase_lists_cannot_place(self):
        self._pause()
        self.feedback_check.return_value = "continue"
        events = self._reply("that works for me")
        self.feedback_check.assert_called_once()
        self.assertEqual(events[-1].to.serviceUrl, convener.AGENTS["procurement"]["url"])
        self.feedback_check.return_value = "stop"
        convener._paused_rounds["c1"]["awaiting_user"] = True
        events = self._reply("I think we've heard enough")
        self.assertEqual([convener_text(e) for e in events], ["OK, ending this round."])

    def test_stop_phrasings(self):
        for text in ("Stop.", "ok, that's enough", "we're done, thanks", "let's wrap up", "that's it"):
            self.assertEqual(convener._quick_pause_reply(text), "stop", text)

    def test_continue_or_done_at_the_last_pause_ends_the_round(self):
        for word in ("continue", "done", "looks great, thanks"):
            self._pause(remaining=())
            events = self._reply(word)
            self.assertEqual([convener_text(e) for e in events], ["Round complete."], word)
            self.assertNotIn("c1", convener._paused_rounds)

    def test_stop_ends_the_round_without_granting_anyone(self):
        self._pause()
        events = self._reply("Stop.")
        self.assertEqual([convener_text(e) for e in events], ["OK, ending this round."])
        self.assertNotIn("c1", convener._paused_rounds)

    def test_unticking_round_robin_treats_the_message_as_a_new_question(self):
        self._pause()
        classification = {"action": "ask_agents", "addressed_agent_key": None, "agent_keys": ["nutrition"]}
        with patch.object(convener, "classify_utterance", return_value=classification) as mocked:
            self._reply("what about desserts?", routing_mode="")
        mocked.assert_called_once()
        self.assertNotIn("c1", convener._paused_rounds)

    def test_a_question_while_a_resumed_agent_is_answering_replaces_the_round(self):
        self._pause()
        convener._paused_rounds["c1"].update(awaiting_user=False, current="procurement")
        classification = {"action": "ask_agents", "addressed_agent_key": None, "agent_keys": ["nutrition"]}
        with patch.object(convener, "classify_utterance", return_value=classification) as mocked:
            self._reply("actually, plan dinners instead")
        mocked.assert_called_once()
        self.assertNotIn("c1", convener._paused_rounds)

    def test_a_round_paused_too_long_is_forgotten(self):
        self._pause()
        convener._paused_rounds["c1"]["updated"] -= convener.PAUSED_ROUND_TTL_S + 1
        self.assertIsNone(convener._get_paused_round("c1"))
        self.assertNotIn("c1", convener._paused_rounds)


class FeedbackCheckTests(unittest.TestCase):
    def test_verdicts(self):
        for raw, expected in (("FEEDBACK", "feedback"), ("feedback.", "feedback"), ("NEW", "new"),
                              (" New request", "new"), ("CONTINUE", "continue"), ("Stop", "stop"),
                              ("hmm", "feedback")):
            with patch.object(convener.llm_utils, "chat_sync", return_value=raw):
                self.assertEqual(convener._classify_reply_at_pause("x", "q", "nutrition"), expected, raw)

    def test_the_prompt_names_the_question_and_the_specialist(self):
        with patch.object(convener.llm_utils, "chat_sync", return_value="FEEDBACK") as mocked:
            convener._classify_reply_at_pause("make it vegetarian", "plan lunches", "nutrition")
        system_prompt, user_text = mocked.call_args.args[:2]
        self.assertIn("plan lunches", system_prompt)
        self.assertIn("Nutrition Specialist", system_prompt)
        self.assertEqual(user_text, "make it vegetarian")

    def test_an_unavailable_llm_counts_as_feedback(self):
        with patch.object(convener.llm_utils, "chat_sync", side_effect=TimeoutError):
            self.assertEqual(convener._classify_reply_at_pause("x", "q", "nutrition"), "feedback")


class ConversantRecordsTests(unittest.TestCase):
    """_conversant_records reads BOTH conversation.conversants (identity)
    and the separate conversation.floorGranted list of currently-granted
    speakerUris (see floor_router.py's delegate_to_convener, and OFP 1.1.1
    section 1.6's own definition of floorGranted as "an array of
    speakerURIs") into one flat per-conversant floorGranted bool -- needed
    so a direct address to one agent can revoke every other currently-
    granted agent. Uses speakerUri values distinct from serviceUrl (as
    conversant_record's "tag:<key>" convention does) so these tests would
    actually fail if floorGranted matching were keyed on serviceUrl
    instead, the way it used to be."""

    def test_marks_conversants_present_in_floor_granted_list(self):
        conversation = {
            "conversants": [wrapped_conversant("nutrition"), wrapped_conversant("procurement")],
            "floorGranted": ["tag:nutrition"],
        }
        records = convener._conversant_records(conversation)

        by_key = {r["speakerUri"]: r["floorGranted"] for r in records}
        self.assertTrue(by_key["tag:nutrition"])
        self.assertFalse(by_key["tag:procurement"])

    def test_missing_floor_granted_field_defaults_everyone_to_false(self):
        conversation = {"conversants": [wrapped_conversant("nutrition")]}
        records = convener._conversant_records(conversation)

        self.assertFalse(records[0]["floorGranted"])

    def test_floor_granted_match_is_case_and_slash_insensitive(self):
        conversation = {
            "conversants": [wrapped_conversant("nutrition")],
            "floorGranted": ["TAG:NUTRITION/"],
        }
        records = convener._conversant_records(conversation)

        self.assertTrue(records[0]["floorGranted"])


class RevokeEventsForOtherGrantedAgentsTests(unittest.TestCase):
    def test_revokes_every_other_granted_agent(self):
        records = [
            conversant_record("nutrition", floor_granted=True),
            conversant_record("procurement", floor_granted=True),
            conversant_record("shopping_list", floor_granted=False),
        ]
        events = convener._revoke_events_for_other_granted_agents("procurement", records)

        self.assertEqual(len(events), 1)
        self.assertEqual(events[0].to.serviceUrl, convener.AGENTS["nutrition"]["url"])

    def test_excluded_agent_is_never_revoked_even_if_granted(self):
        records = [conversant_record("procurement", floor_granted=True)]
        events = convener._revoke_events_for_other_granted_agents("procurement", records)

        self.assertEqual(events, [])

    def test_no_one_granted_returns_no_events(self):
        records = [conversant_record("nutrition", floor_granted=False)]
        events = convener._revoke_events_for_other_granted_agents("procurement", records)

        self.assertEqual(events, [])


class ClassifySpeakerTests(unittest.TestCase):
    def test_recognizes_a_known_specialist(self):
        self.assertEqual(convener._classify_speaker("tag:nutrition", ALL_RECORDS), "specialist")

    def test_treats_unknown_speaker_as_human(self):
        self.assertEqual(convener._classify_speaker("tag:some-human-client", ALL_RECORDS), "human")

    def test_non_specialist_conversant_is_a_guest(self):
        records = ALL_RECORDS + [GUEST_RECORD]
        self.assertEqual(convener._classify_speaker("http://localhost:8767", records), "guest")

    def test_guest_matched_by_service_url_too(self):
        records = ALL_RECORDS + [{"speakerUri": "tag:stella", "serviceUrl": "http://localhost:8767/", "floorGranted": False}]
        self.assertEqual(convener._classify_speaker("http://localhost:8767", records), "guest")


class DecideDelegatedUtteranceDispatchTests(unittest.TestCase):
    """End-to-end through _decide_delegated_utterance using real openfloor
    Event/Parameters objects, matching what handle_envelope_json actually
    hands it (not hand-built plain dicts)."""

    def _utterance_event(self, speaker_uri, text, round_question, round_routing_mode="", round_turn_order=None):
        dialog = convener.DialogEvent(speakerUri=speaker_uri)
        text_feature = convener.TextFeature()
        text_feature.tokens = [convener.Token(value=text)]
        dialog.features = {"text": text_feature}
        params = convener.Parameters({
            "roundHistory": [],
            "roundTurnOrder": round_turn_order or [],
            "roundQuestion": round_question,
            "roundRoutingMode": round_routing_mode,
            "roundMaxWords": 50,
        })
        return convener.UtteranceEvent(dialogEvent=dialog, parameters=params)

    def test_fresh_human_utterance_routes_to_human_decision(self):
        classification = {"action": "ask_specific_agent", "addressed_agent_key": "nutrition", "agent_keys": []}
        event = self._utterance_event("tag:human", "ignored -- roundQuestion wins", "how many calories?")
        with patch.object(convener, "classify_utterance", return_value=classification) as mocked:
            events = convener._decide_delegated_utterance(event, {"conversants": ALL_WRAPPED_RECORDS})

        mocked.assert_called_once()
        self.assertEqual(mocked.call_args.args[0], "how many calories?")
        self.assertIsInstance(events[0], convener.GrantFloorEvent)

    def test_specialist_reply_routes_to_specialist_decision(self):
        # No round_turn_order given -> other specialists' original replies
        # may still be pending, so only the speaker is revoked here (see
        # DecideForSpecialistReplyTests for the full revoke-scope coverage).
        event = self._utterance_event("tag:nutrition", "About 450 kcal", "how many calories?", round_routing_mode="")
        events = convener._decide_delegated_utterance(event, {"conversants": ALL_WRAPPED_RECORDS})

        self.assertEqual(len(events), 1)
        self.assertIsInstance(events[0], convener.RevokeFloorEvent)
        self.assertEqual(events[0].to.speakerUri, "tag:nutrition")
        self.assertEqual(events[0].to.speakerUri, "tag:nutrition")

    def test_empty_round_question_yields_no_decision(self):
        event = self._utterance_event("tag:human", "hi", "")
        events = convener._decide_delegated_utterance(event, {"conversants": ALL_WRAPPED_RECORDS})
        self.assertEqual(events, [])

    def test_guest_agent_reply_does_not_restart_the_round(self):
        # Without the guest check this would be classified "human" and the
        # round's question re-routed to every specialist again.
        event = self._utterance_event("http://localhost:8767", "Here are some Jupiter images", "plan a lunch menu")
        conversation = {"conversants": ALL_WRAPPED_RECORDS + [{"identification": GUEST_RECORD}]}
        with patch.object(convener, "classify_utterance") as mocked:
            events = convener._decide_delegated_utterance(event, conversation)

        mocked.assert_not_called()
        # Its turn is over: the only decision is to close its floor.
        self.assertEqual(len(events), 1)
        self.assertIsInstance(events[0], convener.RevokeFloorEvent)
        self.assertEqual(events[0].to.serviceUrl, "http://localhost:8767/")

    def test_guest_utterance_is_revoked_even_outside_a_round(self):
        event = self._utterance_event("http://localhost:8767", "Hi, I'm Stella", "")
        conversation = {"conversants": ALL_WRAPPED_RECORDS + [{"identification": GUEST_RECORD}]}
        events = convener._decide_delegated_utterance(event, conversation)
        self.assertIsInstance(events[0], convener.RevokeFloorEvent)

    def test_human_question_addressed_to_a_guest_is_not_routed(self):
        event = self._utterance_event("tag:human", "show me jupiter", "show me jupiter")
        event.to = convener.To(serviceUrl="http://localhost:8767/", private=True)
        conversation = {"conversants": ALL_WRAPPED_RECORDS + [{"identification": GUEST_RECORD}]}
        with patch.object(convener, "classify_utterance") as mocked:
            events = convener._decide_delegated_utterance(event, conversation)

        self.assertEqual(events, [])
        mocked.assert_not_called()

    def test_private_question_to_a_specialist_is_relayed_privately_not_broadcast(self):
        event = self._utterance_event("tag:human", "ignored -- roundQuestion wins", "what's in the nutrition budget?")
        event.to = convener.To(serviceUrl=convener.AGENTS["nutrition"]["url"], private=True)
        with patch.object(convener, "classify_utterance") as mocked:
            events = convener._decide_delegated_utterance(event, {"conversants": ALL_WRAPPED_RECORDS})

        mocked.assert_not_called()  # the user already chose the recipient
        self.assertIsInstance(events[0], convener.GrantFloorEvent)
        self.assertEqual(events[0].to.serviceUrl, convener.AGENTS["nutrition"]["url"])
        relay = events[1]
        self.assertIsInstance(relay, convener.UtteranceEvent)
        self.assertTrue(relay.to.private)
        self.assertEqual(relay.to.serviceUrl, convener.AGENTS["nutrition"]["url"])
        # the user's own utterance, so the private answer goes back to the user
        self.assertEqual(relay.dialogEvent.speakerUri, "tag:human")

    def test_private_question_relay_works_through_handle_envelope_json(self):
        # The delegated copy arrives as plain JSON -- the relay must be
        # rebuilt as a proper dialog event, or openfloor rejects it.
        ident = lambda url, name: {"identification": {"speakerUri": url, "serviceUrl": url, "conversationalName": name,
                                                      "organization": "", "synopsis": ""}}
        nutrition = convener.AGENTS["nutrition"]["url"]
        envelope = {"openFloor": {
            "schema": {"version": "1.1"},
            "conversation": {"id": "c", "conversants": [ident(nutrition, "Nutrition")], "floorGranted": []},
            "sender": {"speakerUri": "tag:web-floor,2026:floor-manager"},
            "events": [{"eventType": "utterance", "to": {"serviceUrl": nutrition, "private": True},
                        "parameters": {"dialogEvent": {"speakerUri": "tag:human", "features": {"text": {"tokens": [{"value": "Confidential"}]}}},
                                       "roundHistory": [], "roundTurnOrder": [], "roundQuestion": "Confidential",
                                       "roundRoutingMode": "", "roundMaxWords": 0}}],
        }}
        events = json.loads(convener.handle_envelope_json(json.dumps(envelope)))["openFloor"]["events"]
        self.assertEqual([e["eventType"] for e in events], ["grantFloor", "utterance"])
        relay = events[1]
        self.assertEqual(relay["to"]["serviceUrl"], nutrition)
        self.assertTrue(relay["to"]["private"])
        self.assertEqual(relay["parameters"]["dialogEvent"]["speakerUri"], "tag:human")
        self.assertEqual(relay["parameters"]["dialogEvent"]["features"]["text"]["tokens"][0]["value"], "Confidential")

    def test_a_turn_is_just_the_grant(self):
        events = convener._turn_events("inventory", ALL_RECORDS)
        self.assertEqual([type(e) for e in events], [convener.GrantFloorEvent])
        self.assertEqual(events[0].to.serviceUrl, convener.AGENTS["inventory"]["url"])
        self.assertEqual(convener._turn_events("not-an-agent", ALL_RECORDS), [])

    def test_human_question_addressed_to_a_specialist_is_still_routed(self):
        classification = {"action": "ask_specific_agent", "addressed_agent_key": "nutrition", "agent_keys": []}
        event = self._utterance_event("tag:human", "calories?", "how many calories?")
        event.to = convener.To(serviceUrl=convener.AGENTS["nutrition"]["url"])
        conversation = {"conversants": ALL_WRAPPED_RECORDS + [{"identification": GUEST_RECORD}]}
        with patch.object(convener, "classify_utterance", return_value=classification) as mocked:
            events = convener._decide_delegated_utterance(event, conversation)

        mocked.assert_called_once()
        self.assertIsInstance(events[0], convener.GrantFloorEvent)


class DecideFloorRequestTests(unittest.TestCase):
    """A delegated requestFloor is judged on its reason (OFP 1.1.1 section
    1.19: it "should receive a grantFloor or revokeFloor event in response")."""

    SENTINEL = {"speakerUri": "http://127.0.0.1:8307/", "serviceUrl": "http://127.0.0.1:8307/", "floorGranted": False}

    def setUp(self):
        convener._sentinel_issues.clear()
        self.addCleanup(convener._sentinel_issues.clear)

    def _request(self, reason, to=True):
        kwargs = {"reason": reason}
        if to:
            kwargs["to"] = convener.To(speakerUri="http://127.0.0.1:8307/")
        from openfloor.events import RequestFloorEvent
        return RequestFloorEvent(**kwargs)

    def test_a_reported_issue_is_granted(self):
        events = convener._decide_floor_request(self._request("detected an issue: dishes contain severe allergens"), ALL_RECORDS + [self.SENTINEL])
        self.assertEqual(len(events), 1)
        self.assertIsInstance(events[0], convener.GrantFloorEvent)
        self.assertEqual(events[0].to.serviceUrl, "http://127.0.0.1:8307/")

    def test_issue_detected_token_is_granted_however_it_is_worded(self):
        events = convener._decide_floor_request(self._request("@issueDetected Tuesday's dish is unlabeled"), ALL_RECORDS + [self.SENTINEL])
        self.assertIsInstance(events[0], convener.GrantFloorEvent)

    def test_bare_token_with_no_description_is_declined(self):
        events = convener._decide_floor_request(self._request("@issueDetected"), ALL_RECORDS + [self.SENTINEL])
        self.assertIsInstance(events[0], convener.RevokeFloorEvent)

    def test_a_reason_with_no_issue_is_declined(self):
        events = convener._decide_floor_request(self._request("more information to add"), ALL_RECORDS + [self.SENTINEL])
        self.assertIsInstance(events[0], convener.RevokeFloorEvent)
        self.assertIn("declined", events[0].reason)

    def test_no_reason_is_declined(self):
        events = convener._decide_floor_request(self._request(""), ALL_RECORDS + [self.SENTINEL])
        self.assertIsInstance(events[0], convener.RevokeFloorEvent)

    def test_no_requester_means_no_decision(self):
        self.assertEqual(convener._decide_floor_request(self._request("detected an issue", to=False), ALL_RECORDS), [])

    def test_delegated_request_goes_through_handle_envelope_json(self):
        envelope = {"openFloor": {
            "schema": {"version": "1.1"},
            "conversation": {"id": "c", "conversants": [{"identification": {
                "speakerUri": "http://127.0.0.1:8307/", "serviceUrl": "http://127.0.0.1:8307/",
                "conversationalName": "Allergy Sentinel", "organization": "", "synopsis": ""}}]},
            "sender": {"speakerUri": "tag:web-floor,2026:floor-manager"},
            "events": [{"eventType": "requestFloor", "to": {"speakerUri": "http://127.0.0.1:8307/"},
                        "reason": "@issueDetected allergen conflict", "parameters": {"roundHistory": []}}],
        }}
        out = json.loads(convener.handle_envelope_json(json.dumps(envelope)))
        events = out["openFloor"]["events"]
        self.assertEqual([e["eventType"] for e in events], ["grantFloor"])
        self.assertEqual(events[0]["to"]["serviceUrl"], "http://127.0.0.1:8307/")


class SentinelAlertDecisionTests(unittest.TestCase):
    """A sentinel's alert goes to the user, who sends it to the Menu
    Designer (which revises the menu) or overrides it."""

    SENTINEL_URL = "http://127.0.0.1:8307/"
    RECALL_URL = "http://127.0.0.1:8308/"
    ALERT = "Allergy alert: these items contain severe allergens; label them or offer a swap.\nTree nuts: Day 2: Pesto pasta (pesto)"
    RECALL = "Food recall alert: spinach is in an active FDA recall."
    PROMPT = ("Send the allergy alert to the Menu Designer to revise the menu, "
              "or override it and keep the menu as it is?")

    def setUp(self):
        for store in (convener._sentinel_issues, convener._last_menus, convener._paused_rounds):
            store.clear()
            self.addCleanup(store.clear)
        patcher = patch.object(convener, "_classify_alert_reply", return_value="other")
        self.alert_check = patcher.start()
        self.addCleanup(patcher.stop)

    def _conversation(self, keys=None):
        keys = convener.FULL_ANALYSIS_SEQUENCE if keys is None else keys
        sentinels = [{"identification": {"speakerUri": u, "serviceUrl": u}} for u in (self.SENTINEL_URL, self.RECALL_URL)]
        return {"id": "c1", "conversants": [wrapped_conversant(k) for k in keys] + sentinels}

    def _event(self, speaker, text, question, mode="round_robin"):
        return DecideDelegatedUtteranceDispatchTests._utterance_event(None, speaker, text, question, round_routing_mode=mode)

    def _grant(self, url=None):
        from openfloor.events import RequestFloorEvent
        url = url or self.SENTINEL_URL
        records = convener._conversant_records(self._conversation())
        request = RequestFloorEvent(to=convener.To(speakerUri=url), reason="@issueDetected severe allergens")
        events = convener._decide_floor_request(request, records, conv_id="c1")
        self.assertIsInstance(events[0], convener.GrantFloorEvent)

    def _sentinel_says(self, text=None, url=None, keys=None, question="plan next week's lunches"):
        return convener._decide_delegated_utterance(
            self._event(url or self.SENTINEL_URL, text or self.ALERT, question), self._conversation(keys))

    def _user(self, text, mode="round_robin"):
        return convener._decide_delegated_utterance(self._event("tag:human", text, text, mode), self._conversation())

    def _pause_on_menu(self):
        convener._set_paused_round("c1", {"question": "plan next week's lunches", "max_words": 120,
                                          "remaining": ["recipe_portion", "nutrition"], "feedback": [],
                                          "last_key": "menu_designer", "last_answer": "Day 2: Pesto pasta",
                                          "current": None, "awaiting_user": True})
        convener._note_menu("c1", "Day 1: Chicken curry\nDay 2: Pesto pasta")

    def test_a_granted_alert_is_put_to_the_user(self):
        self._grant()
        events = self._sentinel_says()
        self.assertIsInstance(events[0], convener.RevokeFloorEvent)
        self.assertEqual(events[0].to.serviceUrl, self.SENTINEL_URL)
        self.assertEqual(convener_text(events[1]), self.PROMPT)
        self.assertEqual(convener._sentinel_issues["c1"]["alerts"], [self.ALERT])

    def test_a_guest_not_granted_for_an_issue_is_just_revoked(self):
        events = self._sentinel_says()
        self.assertEqual(len(events), 1)
        self.assertIsInstance(events[0], convener.RevokeFloorEvent)
        # and a grant is used once: its next utterance isn't an alert
        self._grant()
        self._sentinel_says()
        self.assertEqual(len(self._sentinel_says("Allergy alert: again")), 1)

    def test_two_alerts_are_one_decision(self):
        self._grant()
        self._grant(self.RECALL_URL)
        self._sentinel_says()
        events = self._sentinel_says(self.RECALL, url=self.RECALL_URL)
        self.assertEqual(convener_text(events[1]),
                         "Send the allergy and food recall alerts to the Menu Designer to revise the menu, "
                         "or override them and keep the menu as it is? You can also decide on each one separately.")

    def _two_alerts(self):
        self._pause_on_menu()
        self._grant()
        self._grant(self.RECALL_URL)
        self._sentinel_says()
        self._sentinel_says(self.RECALL, url=self.RECALL_URL)

    def test_overriding_one_alert_asks_about_the_other(self):
        self._two_alerts()
        events = self._user("Override the food recall alert")
        self.alert_check.assert_not_called()
        texts = [convener_text(e) for e in events]
        self.assertEqual(texts, ["OK, overriding the food recall alert.", self.PROMPT])
        self.assertFalse(any(isinstance(e, convener.GrantFloorEvent) for e in events))
        self.assertEqual(convener._pending_alerts("c1")["decisions"], {"food recall alert": "override"})

        # ...then sending the other sends only it
        events = self._user("send the allergy alert to the menu designer")
        self.assertEqual(convener_text(events[0]), "Sending the allergy alert to the Menu Designer to revise the menu.")
        revision = convener_text(events[-2])
        self.assertIn("Pesto pasta (pesto)", revision)
        self.assertNotIn("spinach", revision)
        self.assertIsInstance(events[-1], convener.GrantFloorEvent)
        self.assertIsNone(convener._pending_alerts("c1"))

    def test_a_send_waits_for_the_other_alert(self):
        self._two_alerts()
        events = self._user("fix the allergy one")
        texts = [convener_text(e) for e in events]
        self.assertEqual(texts[0], "OK, the allergy alert will go to the Menu Designer.")
        self.assertTrue(texts[1].startswith("Send the food recall alert to the Menu Designer"))
        self.assertFalse(any(isinstance(e, convener.GrantFloorEvent) for e in events))

        # overriding the last one sends the held alert
        events = self._user("ignore it")
        texts = [convener_text(e) for e in events[:2]]
        self.assertEqual(texts[:2], ["OK, overriding the food recall alert.",
                                     "Sending the allergy alert to the Menu Designer to revise the menu."])
        self.assertNotIn("spinach", convener_text(events[-2]))

    def test_both_decided_in_one_reply(self):
        self._two_alerts()
        events = self._user("override the recall alert and send the allergy one")
        texts = [convener_text(e) for e in events[:2]]
        self.assertEqual(texts[:2], ["OK, overriding the food recall alert.",
                                     "Sending the allergy alert to the Menu Designer to revise the menu."])

    def test_overriding_every_alert_one_at_a_time_keeps_the_menu(self):
        self._two_alerts()
        self._user("override the allergy alert")
        events = self._user("override the recall alert")
        texts = [convener_text(e) for e in events]
        self.assertEqual(texts[0], "OK, overriding the food recall alert -- the menu stays as it is.")
        self.assertIn("Would you like to make any changes to this menu?", texts[1])

    def test_one_answer_for_all_still_decides_every_alert(self):
        self._two_alerts()
        events = self._user("send them all")
        self.assertEqual(convener_text(events[0]),
                         "Sending the allergy and food recall alerts to the Menu Designer to revise the menu.")
        self.assertIn("spinach", convener_text(events[-2]))

    def test_a_mixed_reply_the_phrases_cant_place_goes_to_the_llm(self):
        self._two_alerts()
        with patch.object(convener, "_classify_alert_decisions",
                          return_value={"allergy alert": "send"}) as mixed:
            events = self._user("swap the pesto, but I'm not sure about the spinach")
        mixed.assert_called_once()
        self.assertEqual(convener_text(events[0]), "OK, the allergy alert will go to the Menu Designer.")
        self.assertEqual(convener._pending_alerts("c1")["notes"],
                         ["swap the pesto, but I'm not sure about the spinach"])

    def test_naming_an_alert_that_isnt_open_is_not_a_yes_to_the_open_one(self):
        self._grant()
        self._sentinel_says()
        self._user("override the recall alert")
        self.alert_check.assert_called_once()   # not decided by the phrase list

    def test_quick_per_alert_decisions(self):
        kinds = ["allergy alert", "food recall alert"]
        cases = {
            "override the food recall alert": {"food recall alert": "override"},
            "Send the allergy alert to the Menu Designer": {"allergy alert": "send"},
            "fix the allergen one, ignore the recall one": {"allergy alert": "send", "food recall alert": "override"},
            "skip the recall sentinel": {"food recall alert": "override"},
        }
        for text, expected in cases.items():
            self.assertEqual(convener._quick_alert_decisions(text, kinds), expected, text)
        for text in ("override it", "send the allergy alert but keep the salmon", "what about the recall alert?"):
            self.assertIsNone(convener._quick_alert_decisions(text, kinds), text)

    def test_no_menu_designer_on_the_floor_means_no_question(self):
        self._grant()
        events = self._sentinel_says(keys=["nutrition"])
        self.assertEqual(len(events), 1)
        self.assertIsNone(convener._pending_alerts("c1"))

    def test_the_alert_question_uses_the_paused_rounds_question(self):
        self._pause_on_menu()
        self._grant()
        self._sentinel_says(question="continue")  # a resumed round's "round question"
        self.assertEqual(convener._sentinel_issues["c1"]["question"], "plan next week's lunches")

    def test_send_has_the_menu_designer_revise_its_menu(self):
        self._pause_on_menu()
        self._grant()
        self._sentinel_says()
        events = self._user("Send the alert to the Menu Designer")
        self.alert_check.assert_not_called()

        self.assertIn("Menu Designer to revise the menu", convener_text(events[0]))
        handoff, grant = events[-2], events[-1]
        self.assertIsInstance(grant, convener.GrantFloorEvent)
        self.assertEqual(grant.to.serviceUrl, convener.AGENTS["menu_designer"]["url"])
        self.assertEqual(handoff.to.serviceUrl, convener.AGENTS["menu_designer"]["url"])
        text = convener_text(handoff)
        self.assertTrue(text.startswith("Please revise your menu"))
        self.assertIn("Pesto pasta (pesto)", text)          # the alert
        self.assertIn("Day 1: Chicken curry", text)         # the menu being revised
        self.assertIn("plan next week's lunches", text)
        self.assertNotIn("The user's note", text)

        saved = convener._paused_rounds["c1"]
        self.assertEqual(saved["current"], "menu_designer")
        self.assertFalse(saved["awaiting_user"])
        self.assertEqual(saved["remaining"], ["recipe_portion", "nutrition"])
        self.assertIsNone(convener._pending_alerts("c1"))

    def test_the_revised_menu_gets_a_feedback_pause(self):
        self._pause_on_menu()
        self._grant()
        self._sentinel_says()
        self._user("yes")
        md = convener._lookup_target_for_agent("menu_designer", convener._conversant_records(self._conversation()))
        events = convener._decide_delegated_utterance(
            self._event(md.speakerUri, "Day 2: Lemon herb pasta", "yes"), self._conversation())
        self.assertIn("Would you like to make any changes to this menu?", convener_text(events[-1]))
        self.assertEqual(convener._last_menu("c1"), "Day 2: Lemon herb pasta")

    def test_send_outside_round_robin_grants_the_menu_designer(self):
        self._grant()
        self._sentinel_says()
        events = self._user("fix it", mode="")
        self.assertIsInstance(events[-1], convener.GrantFloorEvent)
        self.assertEqual(events[-1].to.serviceUrl, convener.AGENTS["menu_designer"]["url"])
        self.assertIn("Pesto pasta", convener_text(events[-2]))
        self.assertNotIn("c1", convener._paused_rounds)

    def test_send_with_instructions_passes_them_on(self):
        self._pause_on_menu()
        self._grant()
        self._sentinel_says()
        self.alert_check.return_value = "send"
        events = self._user("send it, but keep a pasta on Day 2")
        self.alert_check.assert_called_once()
        self.assertIn("The user's note: send it, but keep a pasta on Day 2", convener_text(events[-2]))

    def _menu_answer(self, waiting=(), text="Day 2: Pesto pasta"):
        """The Menu Designer's answer in a round that's under way; `waiting`
        are the agents that asked for the floor because of it."""
        convener._set_paused_round("c1", {"question": "plan next week's lunches", "max_words": 120,
                                          "remaining": ["recipe_portion"], "feedback": [], "last_key": None,
                                          "current": "menu_designer", "awaiting_user": False})
        records = convener._conversant_records(self._conversation())
        speaker = convener._lookup_target_for_agent("menu_designer", records).speakerUri
        event = self._event(speaker, text, "plan next week's lunches")
        if waiting:
            event.parameters["pendingFloorRequests"] = list(waiting)
        return self._texts(convener._decide_delegated_utterance(event, self._conversation()))

    @staticmethod
    def _texts(events):
        return [convener_text(e) for e in events if isinstance(e, convener.UtteranceEvent)]

    MENU_QUESTION = ("Would you like to make any changes to this menu? Tell me what to change, or say \"continue\" "
                     "to go on to the Recipe & Portion Specialist, or \"stop\" to end this round.")

    def test_the_menu_question_is_asked_when_no_sentinel_wants_to_speak(self):
        self.assertEqual(self._menu_answer(), [self.MENU_QUESTION])

    def test_the_menu_question_waits_for_the_sentinels_and_their_alerts(self):
        self.assertEqual(self._menu_answer([self.SENTINEL_URL, self.RECALL_URL]), [])
        self._grant()
        self._grant(self.RECALL_URL)
        self.assertEqual(self._texts(self._sentinel_says()), [self.PROMPT])
        texts = self._texts(self._sentinel_says(self.RECALL, url=self.RECALL_URL))
        self.assertEqual(len(texts), 1)
        self.assertTrue(texts[0].startswith("Send the allergy and food recall alerts"))
        # decided: now the question, once
        self.assertEqual(self._texts(self._user("override them")),
                         ["OK, overriding the allergy and food recall alerts -- the menu stays as it is.",
                          self.MENU_QUESTION])

    def test_the_menu_question_is_asked_when_the_sentinels_are_turned_down(self):
        from openfloor.events import RequestFloorEvent
        self._menu_answer([self.SENTINEL_URL, self.RECALL_URL])
        records = convener._conversant_records(self._conversation())
        decline = lambda url: self._texts(convener._decide_floor_request(
            RequestFloorEvent(to=convener.To(speakerUri=url), reason="more to add"), records, conv_id="c1"))
        self.assertEqual(decline(self.SENTINEL_URL), [])  # the other one is still waiting
        self.assertEqual(decline(self.RECALL_URL), [self.MENU_QUESTION])

    def test_yes_to_the_menu_question_asks_what_to_change(self):
        self._pause_on_menu()
        for text in ("yes", "Yes, please!", "I'd like to make some changes"):
            events = self._user(text)
            self.assertEqual(self._texts(events), ["What would you like to change?"], text)
            self.assertEqual(len(events), 1)  # nobody gets the floor yet
        with patch.object(convener, "_classify_reply_at_pause", return_value="feedback"):
            events = self._user("make Day 2 dairy-free")
        self.assertEqual(events[-1].to.serviceUrl, convener.AGENTS["menu_designer"]["url"])
        self.assertIn("make Day 2 dairy-free", convener_text(events[-2]))

    def test_no_to_the_menu_question_goes_on_to_the_next_specialist(self):
        for text in ("no", "No changes", "looks good", "continue"):
            self._pause_on_menu()
            self.assertEqual(self._user(text)[-1].to.serviceUrl, convener.AGENTS["recipe_portion"]["url"], text)

    def test_yes_to_another_specialists_answer_is_still_approval(self):
        self._pause_on_menu()
        convener._paused_rounds["c1"].update(last_key="recipe_portion", remaining=["nutrition"])
        self.assertEqual(self._user("yes")[-1].to.serviceUrl, convener.AGENTS["nutrition"]["url"])

    def test_override_keeps_the_menu_and_returns_to_the_pause(self):
        self._pause_on_menu()
        self._grant()
        self._sentinel_says()
        events = self._user("Override the alert")
        texts = [convener_text(e) for e in events]
        self.assertEqual(texts[0], "OK, overriding the allergy alert -- the menu stays as it is.")
        self.assertIn("Would you like to make any changes to this menu?", texts[1])
        self.assertFalse(any(isinstance(e, convener.GrantFloorEvent) for e in events))
        self.assertTrue(convener._paused_rounds["c1"]["awaiting_user"])
        self.assertIsNone(convener._pending_alerts("c1"))

    def test_a_reply_that_isnt_a_decision_drops_the_alert_and_is_handled_as_usual(self):
        self._pause_on_menu()
        self._grant()
        self._sentinel_says()
        with patch.object(convener, "_classify_reply_at_pause") as pause_check:
            events = self._user("continue")
        pause_check.assert_not_called()
        self.alert_check.assert_called_once()
        self.assertEqual(events[-1].to.serviceUrl, convener.AGENTS["recipe_portion"]["url"])
        self.assertIsNone(convener._pending_alerts("c1"))

    def test_quick_replies(self):
        for text in ("Send the alert to the Menu Designer", "yes", "Yes please!", "ok, fix it", "send it",
                     "send the allergy alert on", "revise the menu", "have the menu designer fix it", "go ahead"):
            self.assertEqual(convener._quick_alert_reply(text), "send", text)
        for text in ("Override the alert", "no", "No thanks.", "ignore it", "keep the menu as it is",
                     "it's fine", "never mind", "override them"):
            self.assertEqual(convener._quick_alert_reply(text), "override", text)
        for text in ("continue", "make it vegetarian", "send it but keep the salmon", ""):
            self.assertIsNone(convener._quick_alert_reply(text), text)



class AlertReplyCheckTests(unittest.TestCase):
    def test_verdicts(self):
        for raw, expected in (("SEND", "send"), ("override.", "override"), ("OTHER", "other"), ("hmm", "other")):
            with patch.object(convener.llm_utils, "chat_sync", return_value=raw):
                self.assertEqual(convener._classify_alert_reply("x", ["Allergy alert: pesto"]), expected, raw)

    def test_the_prompt_quotes_the_alert(self):
        with patch.object(convener.llm_utils, "chat_sync", return_value="SEND") as mocked:
            convener._classify_alert_reply("swap it", ["Allergy alert: pesto"])
        system_prompt, user_text = mocked.call_args.args[:2]
        self.assertIn("Allergy alert: pesto", system_prompt)
        self.assertEqual(user_text, "swap it")

    def test_an_unavailable_llm_changes_nothing(self):
        with patch.object(convener.llm_utils, "chat_sync", side_effect=TimeoutError):
            self.assertEqual(convener._classify_alert_reply("x", ["Allergy alert: pesto"]), "other")

    def test_per_alert_verdicts_one_check_per_alert(self):
        alerts = ["Allergy alert: Day 2: Pesto pasta (pesto)", "Food recall alert: spinach (Day 3: Spinach salad)"]
        kinds = ["allergy alert", "food recall alert"]
        for raw, expected in (
            (["SEND", "OVERRIDE."], {"allergy alert": "send", "food recall alert": "override"}),
            (["UNDECIDED", "override"], {"food recall alert": "override"}),
            (["OTHER", "OTHER"], None),
            (["UNDECIDED", "UNDECIDED"], None),
        ):
            with patch.object(convener.llm_utils, "chat_sync", side_effect=raw) as mocked:
                self.assertEqual(convener._classify_alert_decisions("fix both", alerts, kinds), expected, raw)
            self.assertEqual(mocked.call_count, 2)
            self.assertIn("THE ALERT YOU ARE ASKED ABOUT (the allergy alert)", mocked.call_args_list[0].args[0])
        with patch.object(convener.llm_utils, "chat_sync", side_effect=TimeoutError):
            self.assertIsNone(convener._classify_alert_decisions("x", alerts, kinds))

    def test_a_decision_for_an_alert_the_reply_never_mentions_is_dropped(self):
        alerts = ["Allergy alert: Tree nuts: Day 2: Pesto pasta (pesto)", "Food recall alert: spinach (Day 3: Spinach salad)"]
        kinds = ["allergy alert", "food recall alert"]
        for text, expected in (
            ("the pesto has to go", {"allergy alert": "send"}),
            ("swap the salad", {"food recall alert": "send"}),
            ("fix the nut thing", {"allergy alert": "send"}),
            ("deal with the recall", {"food recall alert": "send"}),
            ("fix both", {"allergy alert": "send", "food recall alert": "send"}),   # "both" covers every alert
            ("sure, go for it", {"allergy alert": "send", "food recall alert": "send"}),  # names none: all stand
        ):
            with patch.object(convener.llm_utils, "chat_sync", return_value="SEND"):
                self.assertEqual(convener._classify_alert_decisions(text, alerts, kinds), expected, text)


if __name__ == "__main__":
    unittest.main()
