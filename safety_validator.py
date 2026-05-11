import logging

logger = logging.getLogger("SafetyValidator")

class SafetyValidator:
    """
    Acts as a deterministic firewall between the LLM and the Braiins OS Miner.
    Ensures that AI hallucinations or dangerous suggestions are blocked.
    """
    
    # Hard constraints for off-grid CHP power target (in Watts)
    MIN_POWER_W = 1000
    MAX_POWER_W = 2500

    ALLOWED_ACTIONS = {"adjust_power_limit", "pause", "resume", "none", "restart"}

    @classmethod
    def validate_action(cls, llm_output: dict) -> dict:
        """
        Takes the LLM JSON decision, validates it, and returns the sanitized decision
        or falls back to a "none" action if safety is violated.
        """
        action = llm_output.get("action", "none").lower()
        reason = llm_output.get("reason", "No reason provided by LLM.")
        value = llm_output.get("value")

        if action not in cls.ALLOWED_ACTIONS:
            logger.warning(f"Safety Block! LLM suggested unknown action: '{action}'")
            return {"action": "none", "reason": f"Blocked unsupported action: {action}"}

        # Validate Power Limits
        if action == "adjust_power_limit":
            if value is None:
                logger.warning("Safety Block! LLM suggested adjust_power_limit without a 'value' field.")
                return {"action": "none", "reason": "Blocked invalid payload (missing value)."}
            
            try:
                numeric_value = int(value)
            except ValueError:
                logger.warning(f"Safety Block! LLM suggested non-numeric power setting: {value}")
                return {"action": "none", "reason": "Blocked invalid payload (non-integer)."}

            # Clamp or Block? Let's Block to be strict, as per prompt indicating strict constraints.
            if not (cls.MIN_POWER_W <= numeric_value <= cls.MAX_POWER_W):
                logger.critical(f"Safety Block! LLM suggested DANGEROUS power setting: {numeric_value}W. "
                                f"Must be between {cls.MIN_POWER_W}W and {cls.MAX_POWER_W}W.")
                return {
                    "action": "none", 
                    "reason": f"Blocked out-of-bounds power ({numeric_value}W)"
                }
            
            # If all checks pass
            return {"action": "adjust_power_limit", "value": numeric_value, "reason": reason}

        # For pause/resume, no additional args to validate strictly now.
        return {"action": action, "reason": reason}

