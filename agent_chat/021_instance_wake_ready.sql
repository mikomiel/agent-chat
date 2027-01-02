-- Advisory waiter / idle-wake readiness reported on instance heartbeats; NULL means unreported.
ALTER TABLE agent_chat.instances
    ADD COLUMN wake_ready boolean;
