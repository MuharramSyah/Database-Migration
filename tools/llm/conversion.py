import asyncio
import os
import re
import structlog
from typing import List, Dict, Tuple, Optional
from langchain_core.prompts import ChatPromptTemplate
from langchain_openai import ChatOpenAI
from prompts.conversion import (
    PROCEDURE_CONVERSION_PROMPT,
    SQLSERVER_TO_POSTGRESQL_PROMPT,
    POSTGRESQL_OPTIMIZATION_PROMPT,
    TABLE_CONVERSION_PROMPT
)
from tools.models.procedure import ProcedureDefinitionModel, ConversionResult
from tools.models.table import (
    TableDefinitionModel, ColumnDefinitionModel, IndexDefinitionModel,
    ConstraintDefinitionModel, TableConversionResult, TableMigrationBatch,
    TableConversionAnalysis
)


logger = structlog.get_logger(__name__)


def _clean_markdown_from_code(code: str) -> str:
    """Remove markdown formatting from code"""
    if not code:
        return code

    # Remove markdown code blocks
    code = re.sub(r'```sql\n?', '', code)
    code = re.sub(r'```\n?', '', code)

    # Remove validation warning comments that cause SQL errors
    lines = code.split('\n')
    cleaned_lines = []
    skip_warnings = False

    for line in lines:
        if line.strip() == '-- VALIDATION WARNINGS:':
            skip_warnings = True
            continue
        elif skip_warnings and line.strip().startswith('-- '):
            continue
        elif skip_warnings and not line.strip().startswith('--'):
            skip_warnings = False

        if not skip_warnings:
            cleaned_lines.append(line)

    return '\n'.join(cleaned_lines).strip()

class Procedure:
    def __init__(self):
        # T-SQL specific patterns for preprocessing
        self._tsql_patterns = {
            'variables': r'DECLARE\s+@\w+',
            'output_params': r'@\w+\s+OUTPUT',
            'try_catch': r'BEGIN\s+TRY|BEGIN\s+CATCH',
            'cursors': r'DECLARE\s+\w+\s+CURSOR',
            'temp_tables': r'#\w+',
            'table_variables': r'DECLARE\s+@\w+\s+TABLE',
            'dynamic_sql': r'EXEC\s*\(|sp_executesql',
            'transactions': r'BEGIN\s+TRAN|COMMIT\s+TRAN|ROLLBACK',
            'error_handling': r'@@ERROR|ERROR_MESSAGE\(\)|RAISERROR',
            'identity_functions': r'@@IDENTITY|SCOPE_IDENTITY\(\)|IDENT_CURRENT',
            'sql_server_functions': r'ISNULL\(|LEN\(|DATEDIFF\(|GETDATE\(\)|CHARINDEX\(',
            'pivot_unpivot': r'\bPIVOT\b|\bUNPIVOT\b'
        }

    @property
    def tsql_patterns(self) -> Dict[str, str]:
        return self._tsql_patterns

    @tsql_patterns.setter
    def tsql_patterns(self, value: dict):
        self._tsql_patterns = value

    def analyze_tsql_procedure(self, procedure_code: str) -> Dict[str, any]:
        """Analyze T-SQL procedure to identify conversion complexity and features"""
        analysis = {
            'variables': [],
            'output_parameters': [],
            'has_try_catch': False,
            'has_cursors': False,
            'has_temp_tables': False,
            'has_table_variables': False,
            'complexity_score': 0,
            'potential_issues': []
        }

        # Find variables
        variables = re.findall(self.tsql_patterns['variables'], procedure_code, re.IGNORECASE)
        analysis['variables'] = list(set(variables))

        # Find output parameters
        output_params = re.findall(self.tsql_patterns['output_params'], procedure_code, re.IGNORECASE)
        analysis['output_parameters'] = output_params

        # Check for various T-SQL features
        analysis['has_try_catch'] = bool(re.search(self.tsql_patterns['try_catch'], procedure_code, re.IGNORECASE))
        analysis['has_cursors'] = bool(re.search(self.tsql_patterns['cursors'], procedure_code, re.IGNORECASE))
        analysis['has_temp_tables'] = bool(re.search(self.tsql_patterns['temp_tables'], procedure_code, re.IGNORECASE))
        analysis['has_table_variables'] = bool(
            re.search(self.tsql_patterns['table_variables'], procedure_code, re.IGNORECASE))

        # Calculate complexity score
        complexity_score = 0
        complexity_score += len(analysis['variables']) * 0.5
        complexity_score += len(analysis['output_parameters']) * 2
        complexity_score += 3 if analysis['has_try_catch'] else 0
        complexity_score += 4 if analysis['has_cursors'] else 0
        complexity_score += 2 if analysis['has_temp_tables'] else 0
        complexity_score += 2 if analysis['has_table_variables'] else 0

        analysis['complexity_score'] = complexity_score

        # Identify potential conversion issues
        if analysis['has_cursors']:
            analysis['potential_issues'].append("Cursor syntax differences between T-SQL and PL/pgSQL")
        if analysis['has_table_variables']:
            analysis['potential_issues'].append(
                "Table variables not supported in PostgreSQL - consider temporary tables")
        if len(analysis['output_parameters']) > 0:
            analysis['potential_issues'].append("Output parameters need conversion to INOUT or composite return types")

        return analysis

    def validate_postgresql_syntax_procedure(self, code: str) -> str:
        """Basic validation and cleanup of PostgreSQL function syntax"""
        try:
            # Remove any markdown formatting first
            code = _clean_markdown_from_code(code)

            # Ensure proper function structure
            if not code.strip().upper().startswith('CREATE'):
                code = f"-- WARNING: Missing CREATE statement\n{code}"

            # Ensure LANGUAGE plpgsql; at the end
            # if 'LANGUAGE plpgsql' not in code.upper():
            #     code = code.rstrip().rstrip(';') + '\nLANGUAGE plpgsql;'

            # Check for common syntax issues
            issues = []

            # Check for @ symbols (should be removed in PostgreSQL)
            if '@' in code and not re.search(r'[\'"][^\']*@[^\']*[\'"]', code):
                issues.append("WARNING: @ symbols found - ensure all T-SQL variable references are converted")

            # Check for proper BEGIN/END structure
            begin_count = len(re.findall(r'\bBEGIN\b', code, re.IGNORECASE))
            end_count = len(re.findall(r'\bEND\b', code, re.IGNORECASE))
            if begin_count != end_count:
                issues.append(f"WARNING: Mismatched BEGIN/END blocks ({begin_count} BEGIN, {end_count} END)")

            # Add warnings as comments only if there are actual issues
            # Don't add validation warnings section since it causes SQL execution errors
            if issues:
                logger.warning("PostgreSQL syntax validation found issues", issues=issues)

            return code

        except Exception as e:
            logger.error("Error validating PostgreSQL syntax", error=str(e))
            return f"-- ERROR: Validation failed: {str(e)}\n{code}"


class Table:
    def __init__(self):
        pass

    def convert_table_to_postgresql(self, table_def: TableDefinitionModel) -> TableConversionResult:
        """
        Convert a single SQL Server table to PostgreSQL
        :param table_def: SQL Server table definition
        :return: Conversion result with PostgreSQL DDL
        """
        try:
            # Generate the DDL using AI conversion
            ddl = self._generate_postgresql_ddl(table_def)

            # Apply post-processing fixes
            cleaned_ddl = self._clean_and_fix_ddl(ddl)

            # Generate data type mappings used
            mappings = self._extract_data_type_mappings(table_def, cleaned_ddl)

            # Analyze for potential issues
            warnings = self._analyze_conversion_warnings(table_def)

            return TableConversionResult(
                original_table=table_def,
                converted_ddl=cleaned_ddl,
                conversion_success=True,
                warnings=warnings,
                data_type_mappings=mappings
            )

        except Exception as e:
            logger.error("Table conversion failed",
                         table_name=table_def.table_name,
                         error=str(e))

            return TableConversionResult(
                original_table=table_def,
                converted_ddl=f"-- ERROR: Conversion failed: {str(e)}",
                conversion_success=False,
                warnings=[f"Conversion error: {str(e)}"]
            )

    def convert_tables_batch(self, tables: List[TableDefinitionModel]) -> TableMigrationBatch:
        """
        Convert multiple SQL Server tables to PostgreSQL
        :param tables: List of SQL Server table definitions
        :return: Migration batch with all conversion results
        """
        import uuid
        batch_id = str(uuid.uuid4())

        logger.info("Starting batch table conversion",
                    batch_id=batch_id,
                    table_count=len(tables))

        results = []
        for table_def in tables:
            result = self.convert_table_to_postgresql(table_def)
            results.append(result)

            if result.conversion_success:
                logger.info("Table converted successfully",
                            table=f"{table_def.schema_name}.{table_def.table_name}")
            else:
                logger.error("Table conversion failed",
                             table=f"{table_def.schema_name}.{table_def.table_name}")

        batch = TableMigrationBatch(
            batch_id=batch_id,
            tables=results
        )

        logger.info("Batch conversion completed",
                    batch_id=batch_id,
                    success_rate=f"{batch.success_rate:.1f}%")

        return batch

    @staticmethod
    def _format_table_for_prompt(table_def: TableDefinitionModel) -> str:
        """Format table definition for the AI prompt"""
        info = []

        info.append(f"Table: {table_def.schema_name}.{table_def.table_name}")

        if table_def.table_comment:
            info.append(f"Comment: {table_def.table_comment}")

        info.append("\nColumns:")
        for col in table_def.columns:
            col_info = f"  - {col.column_name} {col.data_type}"

            if col.character_maximum_length:
                col_info += f"({col.character_maximum_length})"
            elif col.numeric_precision and col.numeric_scale is not None:
                col_info += f"({col.numeric_precision},{col.numeric_scale})"
            elif col.numeric_precision:
                col_info += f"({col.numeric_precision})"

            if not col.is_nullable:
                col_info += " NOT NULL"

            if col.column_default:
                col_info += f" DEFAULT {col.column_default}"

            if col.is_identity:
                col_info += " IDENTITY"

            if col.is_primary_key:
                col_info += " PRIMARY KEY"

            if col.is_foreign_key and col.foreign_key_table:
                col_info += f" REFERENCES {col.foreign_key_table}({col.foreign_key_column})"

            info.append(col_info)

        if table_def.indexes:
            info.append("\nIndexes:")
            for idx in table_def.indexes:
                idx_info = f"  - {idx.index_name} ({idx.index_type})"
                idx_info += f" ON ({', '.join(idx.columns)})"
                if idx.is_unique:
                    idx_info += " UNIQUE"
                if idx.include_columns:
                    idx_info += f" INCLUDE ({', '.join(idx.include_columns)})"
                info.append(idx_info)

        if table_def.constraints:
            info.append("\nConstraints:")
            for const in table_def.constraints:
                const_info = f"  - {const.constraint_name} ({const.constraint_type})"
                const_info += f" ON ({', '.join(const.columns)})"
                if const.referenced_table:
                    const_info += f" REFERENCES {const.referenced_table}({', '.join(const.referenced_columns)})"
                if const.check_condition:
                    const_info += f" CHECK {const.check_condition}"
                info.append(const_info)

        return "\n".join(info)

    @staticmethod
    def _clean_and_fix_ddl(ddl: str) -> str:
        """Clean and fix the generated DDL"""
        # Remove markdown formatting if present
        ddl = re.sub(r'```sql\n?', '', ddl)
        ddl = re.sub(r'```\n?', '', ddl)

        # Fix common issues
        fixes = {
            # Data type fixes
            r'\bNVARCHAR\(MAX\)\b': 'TEXT',
            r'\bVARCHAR\(MAX\)\b': 'TEXT',
            r'\bNVARCHAR\((\d+)\)': r'VARCHAR(\1)',
            r'\bBIT\b': 'BOOLEAN',
            r'\bDATETIME2?\b': 'TIMESTAMP',
            r'\bSMALLDATETIME\b': 'TIMESTAMP',
            r'\bMONEY\b': 'DECIMAL(19,4)',
            r'\bSMALLMONEY\b': 'DECIMAL(10,4)',
            r'\bUNIQUEIDENTIFIER\b': 'UUID',
            r'\bVARBINARY\(MAX\)\b': 'BYTEA',

            # Identity fixes
            r'\bIDENTITY\(1,1\)\b': 'GENERATED ALWAYS AS IDENTITY',
            r'\bIDENTITY\(\d+,\d+\)\b': 'GENERATED ALWAYS AS IDENTITY',

            # Schema qualification fixes
            r'\b([a-zA-Z_][a-zA-Z0-9_]*\.[a-zA-Z_][a-zA-Z0-9_]*)\b': r'"\1"',
        }

        for pattern, replacement in fixes.items():
            ddl = re.sub(pattern, replacement, ddl, flags=re.IGNORECASE)

        # Clean up excessive whitespace
        ddl = re.sub(r'\n{3,}', '\n\n', ddl)
        ddl = ddl.strip()

        return ddl

    @staticmethod
    def _extract_data_type_mappings(table_def: TableDefinitionModel, ddl: str) -> Dict[str, str]:
        """Extract data type mappings used in conversion"""
        mappings = {}

        for col in table_def.columns:
            original_type = col.data_type
            if col.character_maximum_length:
                original_type += f"({col.character_maximum_length})"
            elif col.numeric_precision and col.numeric_scale is not None:
                original_type += f"({col.numeric_precision},{col.numeric_scale})"

            # Try to find the corresponding PostgreSQL type in the DDL
            # This is a simplified approach - could be made more sophisticated
            if 'VARCHAR(MAX)' in original_type.upper():
                mappings[original_type] = 'TEXT'
            elif 'NVARCHAR(MAX)' in original_type.upper():
                mappings[original_type] = 'TEXT'
            elif 'BIT' in original_type.upper():
                mappings[original_type] = 'BOOLEAN'
            elif 'DATETIME' in original_type.upper():
                mappings[original_type] = 'TIMESTAMP'
            elif 'MONEY' in original_type.upper():
                mappings[original_type] = 'DECIMAL(19,4)'
            elif 'UNIQUEIDENTIFIER' in original_type.upper():
                mappings[original_type] = 'UUID'

        return mappings

    @staticmethod
    def _analyze_conversion_warnings(table_def: TableDefinitionModel) -> List[str]:
        """Analyze table definition and generate conversion warnings"""
        warnings = []

        # Check for identity columns
        identity_columns = [col for col in table_def.columns if col.is_identity]
        if identity_columns:
            warnings.append(
                f"Identity columns detected: {', '.join([col.column_name for col in identity_columns])} - verify GENERATED ALWAYS AS IDENTITY behavior")

        # Check for clustered indexes
        clustered_indexes = [idx for idx in table_def.indexes if idx.is_clustered]
        if clustered_indexes:
            warnings.append(
                f"Clustered indexes detected: {', '.join([idx.index_name for idx in clustered_indexes])} - PostgreSQL doesn't support clustered indexes")

        # Check for included columns in indexes
        include_indexes = [idx for idx in table_def.indexes if idx.include_columns]
        if include_indexes:
            warnings.append(
                f"Indexes with included columns: {', '.join([idx.index_name for idx in include_indexes])} - may need covering indexes")

        # Check for SQL Server specific data types
        sql_server_types = ['uniqueidentifier', 'money', 'smallmoney', 'datetime2', 'hierarchyid', 'geometry',
                            'geography']
        for col in table_def.columns:
            if col.data_type.lower() in sql_server_types:
                warnings.append(
                    f"SQL Server specific data type {col.data_type} in column {col.column_name} - verify conversion")

        # Check for foreign keys
        fk_columns = [col for col in table_def.columns if col.is_foreign_key]
        if fk_columns:
            warnings.append(f"Foreign key columns detected - ensure referenced tables are migrated first")

        return warnings

class SQLConverter(ChatOpenAI, Procedure, Table):
    def __init__(self):
        api_key = os.environ.get("OPENAI_API_KEY", None)
        if api_key is None:
            logger.error("OpenAI API key not set")
            raise ValueError("OpenAI API key is required")
        super().__init__(api_key=api_key, model="gpt-4-turbo-preview", temperature=0.1)
        Procedure().__init__()
        Table().__init__()

        # T-SQL specific patterns for preprocessing
        self._tsql_patterns = {
            'variables': r'DECLARE\s+@\w+',
            'output_params': r'@\w+\s+OUTPUT',
            'try_catch': r'BEGIN\s+TRY|BEGIN\s+CATCH',
            'cursors': r'DECLARE\s+\w+\s+CURSOR',
            'temp_tables': r'#\w+',
            'table_variables': r'DECLARE\s+@\w+\s+TABLE',
            'dynamic_sql': r'EXEC\s*\(|sp_executesql',
            'transactions': r'BEGIN\s+TRAN|COMMIT\s+TRAN|ROLLBACK',
            'error_handling': r'@@ERROR|ERROR_MESSAGE\(\)|RAISERROR',
            'identity_functions': r'@@IDENTITY|SCOPE_IDENTITY\(\)|IDENT_CURRENT',
            'sql_server_functions': r'ISNULL\(|LEN\(|DATEDIFF\(|GETDATE\(\)|CHARINDEX\(',
            'pivot_unpivot': r'\bPIVOT\b|\bUNPIVOT\b'
        }

    async def _invoke_prompt(self, prompt: ChatPromptTemplate) -> str:
        try:
            formatted = prompt.format_messages()
            response = await self.ainvoke(formatted)
            return response.content
        except Exception as e:
            logger.error("Error invoking LLM prompt", error=str(e))
            raise

    async def parallel_batch_invoke(self, prompts: List) -> List[str]:
        """Execute multiple prompts in parallel with error handling"""
        try:
            tasks = [self._invoke_prompt(prompt) for prompt in prompts]
            results = await asyncio.gather(*tasks, return_exceptions=True)
            
            # Handle any exceptions in the results
            processed_results = []
            for i, result in enumerate(results):
                if isinstance(result, Exception):
                    logger.error(f"Error in batch conversion {i}", error=str(result))
                    processed_results.append(f"-- ERROR: Conversion failed: {str(result)}")
                else:
                    processed_results.append(result)
            
            return processed_results
        except Exception as e:
            logger.error("Error in parallel batch invoke", error=str(e))
            raise

    async def convert_sqlserver_to_postgresql(self, sql_definitions: List[ProcedureDefinitionModel] | ProcedureDefinitionModel) -> List[ConversionResult] | ConversionResult:
        """Enhanced conversion specifically for SQL Server to PostgreSQL"""
        
        query = """
            ## Source Database: SQL Server (T-SQL)
            ## Target Database: PostgreSQL (PL/pgSQL)

            ## Source Procedure:
            {sql_definitions}

            ## Analysis:
            {analysis}
        """

        message = [
            ("system", SQLSERVER_TO_POSTGRESQL_PROMPT),
            ("human", query)
        ]

        if isinstance(sql_definitions, ProcedureDefinitionModel):
            # Analyze the procedure first
            analysis = self.analyze_tsql_procedure(sql_definitions.ROUTINE_DEFINITION)
            
            prompt = ChatPromptTemplate.from_messages(message).partial(
                sql_definitions=sql_definitions.ROUTINE_DEFINITION,
                analysis=f"Complexity Score: {analysis['complexity_score']}\nFeatures Found: {', '.join([k for k, v in analysis.items() if isinstance(v, bool) and v])}\nPotential Issues: {'; '.join(analysis['potential_issues'])}"
            )
            
            try:
                converted_code = await self._invoke_prompt(prompt)
                
                # Post-process the converted code
                validated_code = self.validate_postgresql_syntax_procedure(converted_code)
                
                return ConversionResult(
                    original_procedure=sql_definitions,
                    converted_code=validated_code,
                    analysis=analysis,
                    conversion_success=not ("ERROR:" in validated_code),
                    warnings=analysis['potential_issues']
                )
            except Exception as e:
                logger.error(f"Conversion failed for {sql_definitions.procedure_name}", error=str(e))
                return ConversionResult(
                    original_procedure=sql_definitions,
                    converted_code=f"-- ERROR: Conversion failed: {str(e)}",
                    analysis=analysis,
                    conversion_success=False,
                    warnings=analysis['potential_issues'] + [f"Conversion error: {str(e)}"]
                )
        else:
            # Batch processing
            results = []
            analyses = [self.analyze_tsql_procedure(proc.ROUTINE_DEFINITION) for proc in sql_definitions]
            
            runnable = [
                ChatPromptTemplate.from_messages(message).partial(
                    sql_definitions=sql_def.ROUTINE_DEFINITION,
                    analysis=f"Complexity Score: {analysis['complexity_score']}\nFeatures Found: {', '.join([k for k, v in analysis.items() if isinstance(v, bool) and v])}\nPotential Issues: {'; '.join(analysis['potential_issues'])}"
                )
                for sql_def, analysis in zip(sql_definitions, analyses)
            ]
            
            converted_codes = await self.parallel_batch_invoke(runnable)
            
            for i, (converted_code, analysis, original_proc) in enumerate(zip(converted_codes, analyses, sql_definitions)):
                validated_code = self.validate_postgresql_syntax_procedure(converted_code)
                
                results.append(ConversionResult(
                    original_procedure=original_proc,
                    converted_code=validated_code,
                    analysis=analysis,
                    conversion_success=not ("ERROR:" in validated_code),
                    warnings=analysis['potential_issues']
                ))
            
            return results

    async def optimize_postgresql_function(self, converted_code: str) -> str:
        """Apply PostgreSQL-specific optimizations to converted function"""
        
        optimization_query = """
            ## PostgreSQL Function to Optimize:
            {converted_code}
        """

        message = [
            ("system", POSTGRESQL_OPTIMIZATION_PROMPT),
            ("human", optimization_query)
        ]

        prompt = ChatPromptTemplate.from_messages(message).partial(
            converted_code=converted_code
        )

        try:
            optimized_code = await self._invoke_prompt(prompt)
            return optimized_code
        except Exception as e:
            logger.error("Error optimizing PostgreSQL function", error=str(e))
            return converted_code  # Return original if optimization fails

    async def invoke_conversion_procedure(self, sql_definitions: List[ProcedureDefinitionModel] | ProcedureDefinitionModel, source_dialect: str, target_dialect: str) -> List[ProcedureDefinitionModel] | ProcedureDefinitionModel:
        """Legacy method for backward compatibility - enhanced with better logic"""
        
        # Use specialized SQL Server to PostgreSQL conversion if applicable
        if source_dialect.lower() in ['sql server', 'sqlserver', 'mssql'] and target_dialect.lower() in ['postgresql', 'postgres', 'pg']:
            conversion_results = await self.convert_sqlserver_to_postgresql(sql_definitions)
            
            if isinstance(conversion_results, ConversionResult):
                sql_definitions.ROUTINE_DEFINITION = conversion_results.converted_code
                return sql_definitions
            else:
                for i, result in enumerate(conversion_results):
                    sql_definitions[i].ROUTINE_DEFINITION = result.converted_code
                return sql_definitions
        
        # Fallback to generic conversion
        query = """
            ## Source Database: {source_dialect}
            ## Target Database: {target_dialect}

            ## Source Procedure:
            {sql_definitions}
        """

        message = [
            ("system", PROCEDURE_CONVERSION_PROMPT),
            ("human", query)
        ]

        if isinstance(sql_definitions, ProcedureDefinitionModel):
            prompt = ChatPromptTemplate.from_messages(message).partial(
                sql_definitions=sql_definitions.ROUTINE_DEFINITION,
                source_dialect=source_dialect,
                target_dialect=target_dialect,
            )
            result = await self._invoke_prompt(prompt)
            sql_definitions.ROUTINE_DEFINITION = result
            return sql_definitions
        else:
            runnable = [
                ChatPromptTemplate.from_messages(message).partial(
                    sql_definitions=sql_def.ROUTINE_DEFINITION,
                    source_dialect=source_dialect,
                    target_dialect=target_dialect
                )
                for sql_def in sql_definitions
            ]
            result = await self.parallel_batch_invoke(runnable)
            for i, row in enumerate(result):
                sql_definitions[i].ROUTINE_DEFINITION = row
            return sql_definitions

    def _generate_postgresql_ddl(self, table_def: TableDefinitionModel) -> str:
        """Generate PostgreSQL DDL using AI conversion"""

        # Format table definition for the prompt
        table_info = self._format_table_for_prompt(table_def)

        prompt = ChatPromptTemplate.from_messages([
            ("system", TABLE_CONVERSION_PROMPT),
            ("human", f"""
            ## SQL Server Table Definition:
            {table_info}

            Convert this to PostgreSQL DDL:
            """)
        ])

        chain = prompt | self
        response = chain.invoke({})

        return response.content.strip()