from __future__ import annotations

import unittest

from felix_ai import state


class StateMachineTest(unittest.TestCase):
    def test_happy_path(self) -> None:
        path = [state.DRAFT, state.PENDING, state.CONFIRMED, state.SUBMITTED, state.DONE]
        for a, b in zip(path, path[1:]):
            self.assertTrue(state.can_transition(a, b), "%s -> %s" % (a, b))

    def test_cancel_from_pending(self) -> None:
        self.assertTrue(state.can_transition(state.PENDING, state.CANCELLED))

    def test_illegal_jumps(self) -> None:
        self.assertFalse(state.can_transition(state.DRAFT, state.DONE))
        self.assertFalse(state.can_transition(state.PENDING, state.SUBMITTED))
        self.assertFalse(state.can_transition(state.DONE, state.CONFIRMED))

    def test_terminal_states_have_no_exit(self) -> None:
        for s in state.TERMINAL_STATES:
            self.assertEqual(state.TRANSITIONS[s], set())

    def test_require_raises(self) -> None:
        with self.assertRaises(state.TransitionError):
            state.require_transition(state.DRAFT, state.DONE)


if __name__ == "__main__":
    unittest.main()
