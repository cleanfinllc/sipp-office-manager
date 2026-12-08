"""
Abstract base class for scheduler providers.

Defines contract for all scheduler implementations (APScheduler, Cloud Scheduler).
"""

from abc import ABC, abstractmethod

class SchedulerProvider(ABC):
    """
    Abstract base class for scheduler providers.
    
    All concrete implementations (APSchedulerProvider, CloudSchedulerProvider) must
    implement these abstract methods.
    """

    @abstractmethod
    def schedule_agent(
        self,
        agent_key: str,
        schedule: str,  # cron expression for Cloud Scheduler, APSchedule format for local
        description: str = "",
    ) -> str:
        """
        Schedule an agent to run on a recurring schedule.
        
        Args:
            agent_key: Key identifying the agent (e.g., 'ar-checker', 'ap-checker')
            schedule: Schedule expression (cron for cloud, cron-compatible for local)
            description: Human-readable description of the schedule
        
        Returns:
            Schedule/job identifier (implementation-specific)
        """
        pass

    @abstractmethod
    def trigger_now(self, agent_key: str) -> None:
        """
        Trigger an agent to run immediately.
        
        Args:
            agent_key: Key identifying the agent (e.g., 'ar-checker', 'ap-checker')
        
        For Cloud Scheduler, this creates an ad-hoc job run.
        For APScheduler, this calls the agent directly.
        """
        pass

    @abstractmethod
    def list_schedules(self) -> list[dict]:
        """
        List all scheduled agent runs.
        
        Returns:
            List of schedule information dicts:
            [
                {
                    "agent_key": str,
                    "schedule": str,
                    "description": str,
                    "next_run": str (ISO 8601 timestamp),
                    "active": bool
                },
                ...
            ]
        """
        pass

    @abstractmethod
    def start(self) -> None:
        """
        Start the scheduler.
        
        For APScheduler, this blocks and runs the scheduler loop.
        For Cloud Scheduler, this is a no-op (scheduling happens externally).
        """
        pass