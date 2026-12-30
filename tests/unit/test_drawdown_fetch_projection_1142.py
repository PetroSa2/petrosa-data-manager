"""dm#1142: the drawdown read must have a compound index."""


def test_pnl_events_has_strategy_timestamp_index():
    import inspect

    from data_manager.db import mongodb_adapter

    src = inspect.getsource(mongodb_adapter)
    assert '[("strategy_id", ASCENDING), ("timestamp", ASCENDING)]' in src
