from typing import List, Optional

import structlog
from sqlalchemy import create_engine, text
from pydantic import BaseModel

from tools.llm.conversion import SQLConverter
from tools.models.procedure import ProcedureDefinitionModel

logger = structlog.get_logger(__name__)

class SQL(SQLConverter):
    def __init__(self):
        self._engine = None
        super().__init__()

    @property
    def engine(self):
        return self._engine

    @engine.setter
    def engine(self, dsn: str):
        self._engine = create_engine(dsn)

    @engine.getter
    def engine(self):
        return self._engine

    def list_schema(self) -> List[str]:
        pass

    def list_tables(self, schema: Optional[str]) -> List[str]:
        pass

    def list_procedure(self, schema: Optional[str]) -> List[ProcedureDefinitionModel]:
        pass

    def create_schema(self, schema: str):
        pass

    def restore_procedure_sql(self, query: str, name: Optional[str], schema: Optional[str] = None) -> bool:
        """
        Restore procedure
        :param query: (str) - Procedure SQL query
        :param name: (str) - Procedure name
        :param schema: (Optional[str]) - Specific schema
        :return:
        """
        with self._engine.connect() as conn:
            try:
                conn.execute(text(query))
                conn.commit()
                logger.info("Restore procedure successfully", procedure_name=name)
                return True
            except Exception as e:
                logger.error("Failed restore store procedure", procedure_name=name)
                return False

    def sql_restore(self, query: str, schema: Optional[str]):
        """
        Restore General SQL Query
        :param query: General SQL query
        :param schema:
        :return:
        """
        if schema:
            if not schema.isidentifier():
                raise ValueError("Invalid schema name")

            query = f"{query} AND ROUTINE_SCHEMA = {schema}"

        with self._engine.connect() as conn:
            try:
                conn.execute(text(query))
                conn.commit()
            except Exception as e:
                logger.error("Failed to restore table", error=str(e))
                raise

    async def convert_procedure(self, sql_definitions: List[ProcedureDefinitionModel] | ProcedureDefinitionModel, target_dialect: str) -> List[ProcedureDefinitionModel] | ProcedureDefinitionModel:
        source_dialect = self._engine.name
        return await self.invoke_conversion_procedure(sql_definitions, source_dialect, target_dialect)