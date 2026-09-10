"""Region names are display labels; candidate evidence comes from distinct controls."""
import pytest
from gui_rewalk.src.core.explore.regions import region_card_similarity, _candidate_recall_score


def controls(names):
    return [{'element': name, 'target': 'Open ' + name, 'action': 'click', 'scope': 'element', 'direction': ''} for name in names]


def score(left, right, *, left_name='Navigation', right_name='Navigation', left_summary='Shared navigation', right_summary='Shared navigation'):
    return _candidate_recall_score(left_name=left_name,right_name=right_name,left_summary=left_summary,right_summary=right_summary,left_operations=controls(left),right_operations=controls(right))


def test_common_name_and_two_common_labels_do_not_recall_different_components():
    assert score(['Media','Playback','Audio','Video','Subtitle','Tools','View','Help'],
                 ['Interface','Audio','Video','Subtitles and OSD','Input and Codecs','Hotkeys']) < .32


def test_changed_name_with_same_control_set_remains_a_candidate():
    labels=['Media','Playback','Audio','Video','Subtitle','Tools','View','Help']
    assert score(labels,labels,left_name='Application commands',right_name='Toolbar',left_summary='Menu entries',right_summary='Global media commands') >= .7


def test_subset_cannot_look_like_an_entire_larger_component():
    small=['Audio','Video'];large=['Media','Playback','Audio','Video','Subtitle','Tools','View','Help']
    assert score(small,large) < .32
    assert score(large,small) == pytest.approx(score(small,large))


def test_repeating_one_label_does_not_create_multiple_distinct_anchors():
    assert score(['More']*5,['More']*5+['Export','Print','Settings','Help']) < .32


def test_empty_generic_name_requires_context_not_only_title():
    assert score([],[],left_summary='media playback',right_summary='account permissions') < .32
