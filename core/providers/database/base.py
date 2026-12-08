"""
Abstract base class for database providers.

Defines contract for all database implementations (SQLite, PostgreSQL).
"""

from abc import ABC, abstractmethod
from contextlib import contextmanager
from typing import Any

class DatabaseProvider(ABC):
    """
    Abstract base class for database providers.
    
    All concrete implementations (SQLiteDBProvider, CloudSQLProvider) must
    implement these abstract methods.
    """

    @abstractmethod
    @contextmanager
    def connect(self, module_name: str):
        """
        Get a database connection for a specific module.
        
        Args:
            module_name: Module name (e.g., 'ar', 'ap', 'om', 'office_manager')
        
        Yields:
            Database connection object (implementation-specific)
        
        Connection is automatically closed when exiting the context manager.
        """
        pass

    @abstractmethod
    def execute(
        self,
        module_name: str,
        sql: str,
        params: tuple | dict | None = None,
    ) -> Any:
        """
        Execute a SQL statement and return results.
        
        For SELECT queries, returns list of tuples (rows).
        For INSERT/UPDATE/DELETE, returns last row ID or affected row count.
        
        Args:
            module_name: Module name (e.g., 'ar', 'ap', 'om', 'office_manager')
            sql: SQL statement to execute
            params: Parameters for parameterized query (tuple for positional, dict for named)
        
        Returns:
            Query results (list of tuples for SELECT, scalar for INSERT/UPDATE/DELETE)
        """
        pass

    @abstractmethod
    def execute_many(
        self,
        module_name: str,
        sql: str,
        params_list: list[tuple] | list[dict],
    ) -> int:
        """
        Execute a SQL statement multiple times with different parameters.
        
        Useful for bulk INSERT operations.
        
        Args:
            module_name: Module name (e.g., 'ar', 'ap', 'om', 'office_manager')
            sql: SQL statement to execute (typically INSERT)
            params_list: List of parameter tuples/dicts
        
        Returns:
            Number of rows inserted/affected
        """
        pass

    @abstractmethod
    def get_analytics_conn(self):
        """
        Get a connection for analytics queries.
        
        This connection may have special properties:
        - For SQLite + DuckDB: Returns DuckDB connection with SQLite DBs attached
        - For PostgreSQL: Returns direct PostgreSQL connection
        
        Yields:
            Analytics connection object (implementation-specific)
        
        Connection is automatically closed when exiting the context manager.
        """
        pass